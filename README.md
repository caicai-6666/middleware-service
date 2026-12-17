# 中间件接入服务

基于 FastAPI 和 RabbitMQ Streams 的中间件后端，为子平台与注册中心（registry）提供统一的身份校验、消息发布、消费确认及临时附件读取入口。接入平台通过 HTTP 访问本服务，无需直接持有 RabbitMQ 连接凭据。

首次使用可从下方的本地启动步骤开始；接口对接参阅 [API 导航](description/api/readme.md)，完整设计与运行说明参阅[项目文档导航](description/readme.md)。开发前须阅读 [AGENTS.md](AGENTS.md) 和[项目目标说明](description/project.md)。

---

## 当前能力

- **平台认证**：启动时将 YAML 平台白名单加载至内存，通过平台代号和密钥登录；后续接口统一使用 Bearer Token 识别调用平台，注册中心可只读验证其他平台令牌。
- **用户缓存**：knowledge-accumulation 与注册中心可维护用户总表，knowledge-accumulation 写入成功登录缓存并全量同步主用户三分区画像，注册中心维护单用户增量资料；资料支持多部门名称列表及在职/离职标识，全表注册和用户信息查询返回任职状态，并提供按 `userid` 只读联合查询基础资料与主用户画像（`portrait`）及仅返回调用平台文件等级的只读查询；以 `userid` 为索引存入 Redis，登录缓存按统一 TTL 自动失效，总表移除表外用户时同步级联清理其登录缓存与画像，其他平台按用户 `access_token` 查询有效登录并续期；详见[用户 Redis 缓存](description/capability/application/user-cache.md)。
- **平台管理员缓存**：以平台代码维护多个管理员 userid，使用 Redis Set 去重，提供 knowledge-accumulation 与注册中心可调用的全量更新接口、注册中心专用的增删接口、当前平台管理员列表和内部成员判断方法，见[平台管理员缓存](description/capability/application/platform-admin-cache.md)。
- **会话保活**：心跳延长会话有效期，定期清理失活平台，并释放其 Stream 客户端资源；同一平台仅允许一个有效登录会话。
- **消息流转**：支持入库申请、入库审核结果、删除申请、删除审批结果和文件权限调整五个流，每个流提供 `publish`、`pull`、`ack` 接口。
- **用户反馈与处理结果**：面向运维平台（`ops-platform`）与各业务子平台提供双链路解耦能力：上行支持全局反馈通道开关、未结清批次续接、一人一平台一批次限一条原子提交、多截图转存与流式下载，以及结批后缓存与磁盘统一清理；下行支持按目标子平台独立维护标准 FIFO 处理结果队列（单条发布去重、带租约认领与确认），见[用户反馈与处理结果 API](description/api/feedback.md)。
- **创意提审与处理结果**：面向创意园（`idea-garden`）与运维平台（`ops-platform`）提供纯 JSON 双向 Redis FIFO 队列（六个 HTTP 接口）：上行传递多版本打包提审包并按 `submission_id` 原子去重，下行传递 `returned` / `rejected` / `adopted_landing` / `landed` 处理结果并按 `(submission_id, status)` 去重，支持单条租约、过期回队头与确认回执幂等，见[创意提审与处理结果 API](description/api/idea-submission.md)。
- **主 Agent 双向消息总线**：面向 `ops-platform` 与各业务应用主 Agent 提供应用无关的异步线性对话与提案（`proposal`）闭环总线（八个 HTTP 接口）：上行共用 `to-ops` 全局队列，下行按 `target_platform_code` 物理隔离 `to-app:{platform_code}` 队列，支持无映射 `message_id` 引用、双阶段幂等、租约自动回收与纯 PDF 临时文件中转清理，见[主 Agent 双向消息总线 API](description/api/agent-channel.md)。
- **智能业务平台多群协作通道（`agent-group`）**：面向 `ops-platform` 与开启 `supports_agent_channel` 的智能业务平台提供多群协作底座（十一个 HTTP 接口）：内建全员大群 `lobby` 与运维托管专题群，采用全局有序群流 + 每平台独立游标与多群保序归并，内置显式 `@` 唤醒、禁言紧急刹车、滑窗频控与连续互 `@` 熔断护栏，见[智能平台多群协作 API](description/api/agent-group.md)。
- **平台 A2A**：广播、首次单聊和续聊共用 Redis 请求队列；首次结果按广播 ID 聚合读取和整轮关闭，带 response_id 的定向请求结果进入单聊反馈流，由顶层按独立窗口持续领取、逐条确认。回复写入自动完成子平台原请求，无需 requests/ack，见[平台 A2A API](description/api/platform-a2a.md)。
- **消费确认**：有界批量预取、逐条交付；处理完成后显式确认，由 RabbitMQ 保存消费进度，结果流按目标平台过滤。
- **发布去重**：依据业务标识和实际接收方的消费进度，拒绝尚未确认消息的重复发布。
- **附件转存**：入库文件保存在本地临时目录，消息仅保存文件引用；registry 可下载文件，确认入库请求后清理附件。新删除申请无需上传文件。

项目目标文档包含后续建设方向；已实现能力与边界以代码和对应专题文档为准。

## 技术与目录

运行环境为 **Python 3.12**，主要依赖 FastAPI、Uvicorn、异步 Stream 客户端 `rstream`、异步 Redis 客户端 `redis` 和 PyYAML，版本固定在 [requirement.txt](requirement.txt)。当前发布去重实现依赖 **RabbitMQ 4.3 及以上版本**的 Stream 协议能力。

```text
middleware-service/
├── app/
│   ├── main.py                  # 应用装配、生命周期与开发启动入口
│   ├── router/                  # HTTP 路由与认证依赖
│   ├── service/                 # 会话、发布、消费和确认逻辑
│   ├── infrastructure/          # RabbitMQ 与 Redis 异步适配
│   └── config/                  # 配置读取与校验
├── data/
│   ├── platform-config/         # 本机平台 YAML 配置
│   ├── ingestion-request/       # file/ 保存入库临时附件
│   ├── deletion-request/        # file/ 仅兼容历史删除附件
│   ├── feedback/                # file/ 保存用户反馈临时截图
│   ├── agent-channel-files/     # 保存主 Agent 消息总线临时 PDF 附件
│   ├── rabbitmq-dev/            # 历史开发目录占位
│   └── redis-dev/               # 历史开发目录占位
├── description/                 # 接口、设计与运行文档
├── .env.example                 # 本机环境配置模板
├── Dockerfile                   # 后端生产镜像
└── requirement.txt              # Python 依赖
```

`data/` 仅将直接子目录的 `.gitkeep` 纳入版本控制；实际配置、附件和本机 RabbitMQ 开发文件不随仓库分发。实际 `.env` 也不纳入 Git。仓库采用默认忽略的白名单，只保存 app 源码、description 文档、根目录构建与配置示例，以及这些目录占位；tests、scripts、experiment 和 IDE 文件均不提交。镜像仅复制运行源码与依赖声明，data 中的附件目录由 Dockerfile 创建。

---

## 消息流与调用顺序

下表中的生产者和消费者是业务角色，底层连接由本服务管理。流名称可通过环境变量修改，HTTP 路由前缀保持不变。

| 默认流名称 | 生产者 | 消费者 | HTTP 路由前缀 |
| --- | --- | --- | --- |
| `ingestion-requests` | 子平台 | registry | `/middleware-service/api/ingestion-requests` |
| `ingestion-results` | registry | 目标子平台 | `/middleware-service/api/ingestion-results` |
| `deletion-requests` | 子平台 | registry | `/middleware-service/api/deletion-requests` |
| `deletion-results` | registry | 目标子平台 | `/middleware-service/api/deletion-results` |
| `file-permission-adjustments` | registry | 目标子平台 | `/middleware-service/api/file-permission-adjustments` |

文件权限调整的请求字段与消费约定见[文件权限调整 API](description/api/file-permission.md)，流名可通过 `RABBITMQ_FILE_PERMISSION_STREAM` 配置。

典型接入流程：

1. 平台调用登录接口，保存 `access_token`，按返回的心跳间隔续期。
2. 子平台发布入库或删除申请，registry 拉取申请并完成业务处理。
3. registry 发布对应审核结果，并确认已处理的申请。
4. 子平台拉取属于自己的结果，完成本平台业务处理后确认结果。

每次 `pull` 最多交付一条消息；当前消息未 `ack` 时，再次拉取会返回该消息。`ack` 提交 `message_id`，客户端无需自行提交 offset。发布成功仅表示消息获得 RabbitMQ 发布确认，不代表审核或删除业务已经完成。

请求流按 `(platform_code, source_id)` 去重，结果流按 `(target_platform_code, request_id)` 去重；对应接收方尚未确认时重复发布返回 `409`。接收方确认后，同一业务标识可以再次发布。

入库审核结果使用 `passport` 数组支持多个通行证；删除申请也支持多个通行证，删除审批结果则使用 `approved` 表示批准或拒绝。字段和兼容规则参阅[通行证集合契约](description/architecture/data/passport.md)。

---

## 本地启动

以下命令均在本项目根目录执行。

### 1. 安装依赖

使用 Python 3.12；已有 `middleware-service` Conda 环境时直接激活，否则先创建：

```bash
conda create -n middleware-service python=3.12
conda activate middleware-service
python -m pip install -r requirement.txt
```

### 2. 准备配置

```bash
cp .env.example .env
mkdir -p data/platform-config
```

修改 `.env` 中的 RabbitMQ 地址、账号密码和流名称，使其与实际部署一致。在 `data/platform-config/platform.yaml` 创建平台白名单，例如：

```yaml
platforms:
  - code: registry
    name: 注册中心
    description: 处理入库与删除申请并发布审核结果。
    secret: "replace-with-registry-secret"
  - code: platform-a
    name: 子平台甲
    description: 提交申请并消费审核结果。
    secret: "replace-with-platform-a-secret"
```

平台表项可配置 `supports_a2a`（是否参与 A2A 协议）、`is_sub_management_platform`（是否为子管理平台）、`is_management_entry`（是否为管理平台入口）、`supports_auto_ops`（是否参与自动化运维）和 `supports_agent_channel`（是否具备主 Agent 智能并接入 `ops-platform` 智能化管理总线），均默认为 false；A2A 子平台须同时启用前两个标记；非运维业务应用接入[主 Agent 双向消息总线](description/api/agent-channel.md)或[智能业务平台多群协作通道](description/api/agent-group.md)时均须显式开启 `supports_agent_channel: true`（否则返回 403）。可用 `a2a_max_inflight`（严格整数 1～100，省略或 null 使用环境默认值）配置本平台的 A2A 请求或单聊反馈窗口，见[平台身份配置](description/capability/application/platform-config.md)。`GET /middleware-service/api/platform/list` 返回全部配置平台及这五个标记和 `a2aresponsibility` 职责说明，不改变现有登录、反馈和消息权限。参与 A2A 的子管理平台必须填写非空职责，例如 `a2aresponsibility: 负责解答合同相关问题。`，其他平台可省略，默认为空字符串。旧 show_in_list 字段已移除，升级时需从 YAML 删除；修改配置后重启生效。

示例密钥必须替换，各平台代号和密钥均须唯一。`RABBITMQ_REGISTRY_PLATFORM_CODE` 必须与注册中心的 `code` 一致。若配置位于其他位置，在启动进程前设置环境变量 `PLATFORM_CONFIG_PATH`，指定 YAML 路径。

常用配置见下表，完整模板以 [.env.example](.env.example) 为准。

| 配置 | 默认值或用途 |
| --- | --- |
| `PLATFORM_SESSION_TTL_SECONDS` | `90`，会话有效期，单位秒 |
| `PLATFORM_HEARTBEAT_INTERVAL_SECONDS` | `30`，建议心跳间隔，必须小于会话有效期 |
| `PLATFORM_SESSION_CLEANUP_INTERVAL_SECONDS` | `10`，失活资源清理周期，单位秒 |
| `USER_CACHE_TTL_SECONDS` | `90`，Redis 用户登录有效期，单位秒 |
| `PLATFORM_A2A_MAX_INFLIGHT_PER_PLATFORM` | `3`，平台 YAML 未设置 a2a_max_inflight 时的默认窗口；子平台用于请求、顶层用于单聊反馈，范围 1～100，自动补齐不传 limit |
| `PLATFORM_A2A_MAX_TASKS_PER_PLATFORM` | `1000`，各子平台未完成请求和顶层未确认单聊反馈的各自容量上限 |
| `PLATFORM_A2A_LEASE_SECONDS` / `PLATFORM_A2A_PULL_RECEIPT_TTL_SECONDS` | `300` / `86400`，任务租约与领取幂等回执秒数，回执保留不能短于租约 |
| `PLATFORM_A2A_COMPLETION_RECEIPT_TTL_SECONDS` | `86400`，子平台完成请求和顶层逐条确认反馈的幂等回执保留秒数 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Redis 连接地址和密码，启动时必须可连接 |
| `REDIS_DB` / `REDIS_KEY_PREFIX` / `REDIS_MAX_CONNECTIONS` | 默认 `0` / `middleware-service` / `20` |
| `RABBITMQ_HOST` / `RABBITMQ_PORT` | 本机默认 `localhost:5552` |
| `RABBITMQ_USER` / `RABBITMQ_PASSWORD` / `RABBITMQ_VHOST` | RabbitMQ 连接身份及虚拟主机 |
| `RABBITMQ_REGISTRY_PLATFORM_CODE` | 默认 `registry`，决定注册中心角色 |
| `FEEDBACK_OPS_PLATFORM_CODE` | 默认 `ops-platform`，决定运维平台角色 |
| `FEEDBACK_MAX_FILES` / `FEEDBACK_MAX_FILE_BYTES` | `5` / `10485760`，单条用户反馈最多截图数及单张图片上限（10 MiB） |
| `FEEDBACK_MAX_ITEMS_PER_BATCH` / `FEEDBACK_BATCH_ACK_RECEIPT_TTL_SECONDS` | `5000` / `86400`，单活跃批次容量上限与结批 ack 回执保留秒数 |
| `FEEDBACK_RESULT_MAX_PER_PLATFORM` / `FEEDBACK_RESULT_LEASE_SECONDS` / `FEEDBACK_RESULT_RECEIPT_TTL_SECONDS` | `1000` / `300` / `86400`，子平台处理结果队列容量、单条认领租约及 ack 回执保留秒数 |
| `IDEA_SUBMISSION_SOURCE_PLATFORM_CODE` | `idea-garden`，创意园平台代号（对应平台 YAML 的 code） |
| `IDEA_SUBMISSION_QUEUE_MAX_SIZE` / `IDEA_SUBMISSION_LEASE_SECONDS` / `IDEA_SUBMISSION_RECEIPT_TTL_SECONDS` | `1000` / `300` / `86400`，创意提审与处理结果双向队列容量、认领租约与回执保留秒数 |
| `AGENT_CHANNEL_LEASE_SECONDS` / `AGENT_CHANNEL_DEDUP_TTL_SECONDS` | `60` / `604800`，主 Agent 消息总线单条认领租约及发布/确认幂等保留秒数 |
| `AGENT_CHANNEL_MAX_CONTENT_BYTES` / `AGENT_CHANNEL_MAX_QUEUE_DEPTH` | `262144` / `10000`，单条 `content` 正文上限（256 KiB）与单队列积压深度上限 |
| `AGENT_CHANNEL_ALLOWED_PLATFORMS` | 默认空（允许全部已开启 `supports_agent_channel: true` 的非运维平台）；可选逗号分隔收紧应用接入白名单 |
| `AGENT_CHANNEL_FILE_DIR` / `AGENT_CHANNEL_MAX_FILE_BYTES` / `AGENT_CHANNEL_MAX_ATTACHMENTS_PER_MESSAGE` | `data/agent-channel-files` / `20971520` / `5`，临时 PDF 存储目录、单文件上限（20 MiB）与单条消息最多附件数 |
| `AGENT_CHANNEL_UNBOUND_FILE_TTL_SECONDS` / `AGENT_CHANNEL_FILE_TTL_SECONDS` / `AGENT_CHANNEL_JANITOR_INTERVAL_SECONDS` | `3600` / `604800` / `300`，未绑定 PDF 过期秒数、已绑定 PDF 保留秒数与孤儿文件扫描周期 |
| `AGENT_GROUP_LOBBY_NAME` / `AGENT_GROUP_LOBBY_DESCRIPTION` | 默认大群（`lobby`）展示名称与用途说明 |
| `AGENT_GROUP_MAX_CUSTOM_ROOMS` / `AGENT_GROUP_MAX_MEMBERS_PER_ROOM` | `100` / `50`，活跃专题群数量上限与单群最大业务平台成员数 |
| `AGENT_GROUP_MAX_CONTENT_BYTES` / `AGENT_GROUP_MAX_MENTIONS_PER_MESSAGE` | `65536` / `20`，群消息 `content` 字节上限（64 KiB）与单条最多 `@` 数 |
| `AGENT_GROUP_MAX_MESSAGES_PER_ROOM` / `AGENT_GROUP_MESSAGE_RETENTION_SECONDS` / `AGENT_GROUP_DEDUP_TTL_SECONDS` | `5000` / `2592000` / `604800`，单群保留条数、保留秒数（30 天）与幂等窗口（7 天） |
| `AGENT_GROUP_RATE_LIMIT_WINDOW_SECONDS` / `AGENT_GROUP_RATE_LIMIT_MAX_MESSAGES` / `AGENT_GROUP_MAX_CONSECUTIVE_AGENT_TURNS` | `600` / `10` / `6`，业务平台滑窗限流与纯 Agent 连续互 `@` 唤醒熔断阈值 |
| `*_CACHE_MAX_MESSAGES` / `*_CACHE_MAX_BYTES` | 五类消费缓存分别配置，默认每平台每流 100 条、4 MiB 原始消息 |

`RABBITMQ_STREAM_MAX_AGE` 和 `RABBITMQ_STREAM_MAX_LENGTH_BYTES` 当前仅预留配置，尚未接入流保留策略，不会自动限制消息保存期限或容量。

平台 YAML 在启动时读取一次。修改 YAML 或 `.env` 后需重启服务，具体规则见[平台身份配置](description/capability/application/platform-config.md)。

开发时频繁重启调用平台，可使用[平台会话快速失效配置](description/capability/application/platform-session.md#本机开发快速失效配置)。停止心跳后，旧会话会按短有效期自动失效，重新登录主动清理过期会话，无需反复重启中间件。

### 3. 准备 RabbitMQ 和 Redis

启动后端前，RabbitMQ 必须可连接，已启用 Stream 插件，且上述五个流已经存在。**流由 RabbitMQ 容器初始化，后端启动只做校验，不负责创建。**

本机 IDE 开发使用同级部署项目的 `docker-compose.dev.yml`，同时启动 RabbitMQ 和 Redis。从本项目根目录执行：

```bash
docker compose --env-file ../middleware-service-deploy/.env \
  -f ../middleware-service-deploy/docker-compose.dev.yml up -d --build --wait
```

先在 deploy 目录按其 `.env.example` 准备实际 `.env`，并将本项目 `.env` 的 RabbitMQ、Redis 凭据与之保持一致；本机连接地址为 `127.0.0.1:5552` 和 `127.0.0.1:6379`。生产 Compose 使用独立项目名、网络和数据卷。未取得 deploy 仓库时，也可连接已初始化的中间件，后端仓库不分发本机 Compose。

RabbitMQ 配置与广播地址见 [RabbitMQ Streams 本地开发环境](description/capability/infrastructure/rabbitmq-stream.md)，Redis 连接与持久化见 [Redis 部署](description/capability/infrastructure/redis.md)。原 `data/rabbitmq-dev/`、`data/redis-dev/` 仅保留占位，不再作为当前启动入口；历史开发卷不会自动迁移到新 Compose。

### 4. 启动与验证

```bash
python -m app.main
```

本地监听 `127.0.0.1:22000`，默认单 worker，关闭热重载；修改代码后需手动重启。需要开发热重载时使用[显式 Uvicorn 命令](description/capability/application/fastapi.md#安装与启动)。重启会清空内存会话，调用平台需要重新登录，Redis 用户资料和仍有效的用户登录不主动清空。

```bash
curl http://127.0.0.1:22000/middleware-service/api/health
```

健康接口返回 `{"status":"ok"}`。该接口用于应用存活检查，不代表对 RabbitMQ 的持续健康检查。

| 入口 | 地址 |
| --- | --- |
| 业务 API 基础路径 | `http://127.0.0.1:22000/middleware-service/api` |
| Swagger UI | `http://127.0.0.1:22000/docs` |
| ReDoc | `http://127.0.0.1:22000/redoc` |
| OpenAPI Schema | `http://127.0.0.1:22000/openapi.json` |

登录入口为 `POST /middleware-service/api/platform/login`，请求 JSON 包含 `platform_code` 和 `secret`。除登录及健康检查外，接口均通过 `Authorization: Bearer <access_token>` 认证，调用平台身份从会话中注入。完整请求示例见 [API 导航](description/api/readme.md)。

---

## 容器部署

本项目只维护后端 `Dockerfile`；生产 Compose、环境模板、平台配置模板及 RabbitMQ、Redis 镜像由独立的 `middleware-service-deploy` 项目维护，部署操作入口为该项目的 README.md。生产目录约定如下：

```text
middleware-service-deploy/
├── README.md                    # 部署步骤、升级与持久卷说明
├── docker-compose.yml
├── .env.example
├── .env
├── platform.yaml.example
├── platform.yaml
├── rabbitmq/                    # RabbitMQ Dockerfile、初始化及配置
├── redis/                       # Redis Dockerfile、启动脚本及配置
└── middleware-service/          # 将本仓库拉取到这里
    ├── Dockerfile
    └── app/
```

在部署项目目录中准备配置并启动：

```bash
cp .env.example .env
cp platform.yaml.example platform.yaml
# 编辑上述文件，填写实际平台密钥、RabbitMQ 凭据及部署参数。
docker compose up -d --build --wait
```

Compose 同时部署 Redis，启用密码认证、AOF 持久化和独立命名卷，仅通过内部地址 `redis:6379` 访问。已有部署需在 `.env` 中补充 `REDIS_PASSWORD`；后端等待 Redis 健康后启动。后端已使用 Redis 保存用户资料及登录状态，具体配置见 [Redis 容器部署](description/capability/infrastructure/redis.md)。

后端容器工作目录为 `/workspace`，监听 `8000`，默认单 worker、无热重载。平台 YAML 只读挂载至 `/data/platform-config/platform.yaml`，由 `PLATFORM_CONFIG_PATH` 指定。Compose 统一向 RabbitMQ 与后端注入凭据，后端通过内部地址 `rabbitmq:5552` 连接；生产配置不向宿主机发布 RabbitMQ 端口。

RabbitMQ 容器幂等初始化五个流并通过健康检查后，后端再启动。已有部署增加流时需先重建并启动 RabbitMQ 镜像，再更新后端；已有消息及 offset 保留。RabbitMQ 数据、入库临时文件、历史删除附件、用户反馈截图以及主 Agent 总线临时 PDF 附件（`feedback-files` 与 `agent-channel-files`）分别使用持久卷。完整构建、挂载与账号维护说明见[应用容器镜像](description/capability/application/container-image.md)。

## 运行边界

- 会话、预取缓存和发布并发控制均在单进程内维护，当前应保持一个后端实例、一个 worker；重启后需重新登录，消费进度从 RabbitMQ 恢复。
- 消费可能在未确认、断线或重启后再次交付，业务处理方仍需实现幂等。文件、消息与业务处理之间没有跨系统事务，不承诺端到端恰好一次处理。
- 发布确认超时可能存在结果不确定性，应结合响应中的消息标识排查，避免盲目重复提交。
- 入库附件在 registry 确认后删除，当前没有定时清理异常遗留附件的后台补偿；消息和附件均不承担永久归档职责。
- 持久卷用于容器重建后的数据保留，不等同于单节点断电零丢失；具体边界见 [RabbitMQ 持久化说明](description/capability/infrastructure/rabbitmq-stream.md#运行维护与持久化边界)。

更多接口、配置及设计说明统一从[项目文档导航](description/readme.md)进入。
