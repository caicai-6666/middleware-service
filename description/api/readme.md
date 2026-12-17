# API 导航

本文汇总已注册并文档化的 HTTP 接口。自动生成的 Schema 位于运行服务的 `/openapi.json`。

## 接口目录

| 接口 | 方法 | 完整路径 |
| --- | --- | --- |
| [应用存活检查](health.md#应用存活检查) | `GET` | `/middleware-service/api/health` |
| [平台登录](platform.md#平台登录) | `POST` | `/middleware-service/api/platform/login` |
| [平台心跳](platform.md#平台心跳) | `POST` | `/middleware-service/api/platform/heartbeat` |
| [只读校验平台令牌](platform.md#只读校验平台令牌) | `POST` | `/middleware-service/api/platform/token/verify` |
| [查询所有平台](platform.md#查询所有平台) | `GET` | `/middleware-service/api/platform/list` |
| [全量更新平台管理员](platform.md#全量更新平台管理员) | `POST` | `/middleware-service/api/platform/admins/full-table` |
| [新增平台管理员](platform.md#新增平台管理员) | `POST` | `/middleware-service/api/platform/admins/add` |
| [删除平台管理员](platform.md#删除平台管理员) | `POST` | `/middleware-service/api/platform/admins/remove` |
| [查询当前平台管理员](platform.md#查询当前平台管理员) | `GET` | `/middleware-service/api/platform/admins/list` |
| [重建用户信息总表](user.md#重建用户信息总表) | `POST` | `/middleware-service/api/user/full-table` |
| [全量同步主用户三分区画像](user.md#全量同步主用户三分区画像) | `POST` | `/middleware-service/api/user/portraits/full-table` |
| [更新单个用户信息](user.md#更新单个用户信息) | `POST` | `/middleware-service/api/user/update` |
| [写入用户登录缓存](user.md#写入用户登录缓存) | `PUT` | `/middleware-service/api/user/login-cache` |
| [查询并续期用户登录缓存](user.md#查询并续期用户登录缓存) | `POST` | `/middleware-service/api/user/login-cache` |
| [查询用户在本平台的文件权限](user.md#查询用户在本平台的文件权限) | `POST` | `/middleware-service/api/user/file-permission` |
| [按用户标识查询基础资料](user.md#按用户标识查询基础资料) | `POST` | `/middleware-service/api/user/info` |
| [发布平台 A2A 请求](platform-a2a.md#发布请求) | `POST` | `/middleware-service/api/platform-a2a/requests/publish` |
| [领取平台 A2A 请求](platform-a2a.md#领取请求) | `POST` | `/middleware-service/api/platform-a2a/requests/pull` |
| [发布平台 A2A 回复](platform-a2a.md#发布回复) | `POST` | `/middleware-service/api/platform-a2a/replies/publish` |
| [读取平台 A2A 回复包](platform-a2a.md#读取回复包) | `POST` | `/middleware-service/api/platform-a2a/replies/pull` |
| [确认平台 A2A 回复包](platform-a2a.md#确认回复包) | `POST` | `/middleware-service/api/platform-a2a/replies/ack` |
| [领取平台 A2A 单聊反馈](platform-a2a.md#领取单聊反馈) | `POST` | `/middleware-service/api/platform-a2a/direct-replies/pull` |
| [确认平台 A2A 单聊反馈](platform-a2a.md#确认单聊反馈) | `POST` | `/middleware-service/api/platform-a2a/direct-replies/ack` |
| [提交入库请求](ingestion.md#提交入库请求) | `POST` | `/middleware-service/api/ingestion-requests/publish` |
| [拉取一条入库请求](ingestion.md#拉取一条入库请求) | `POST` | `/middleware-service/api/ingestion-requests/pull` |
| [确认处理完成](ingestion.md#确认处理完成) | `POST` | `/middleware-service/api/ingestion-requests/ack` |
| [提交审核反馈](ingestion-review.md#提交审核反馈) | `POST` | `/middleware-service/api/ingestion-results/publish` |
| [拉取审核反馈](ingestion-review.md#拉取审核反馈) | `POST` | `/middleware-service/api/ingestion-results/pull` |
| [确认审核反馈](ingestion-review.md#确认审核反馈) | `POST` | `/middleware-service/api/ingestion-results/ack` |
| [提交删除申请](deletion.md#提交删除申请) | `POST` | `/middleware-service/api/deletion-requests/publish` |
| [拉取删除申请](deletion.md#拉取删除申请) | `POST` | `/middleware-service/api/deletion-requests/pull` |
| [确认删除申请](deletion.md#确认删除申请) | `POST` | `/middleware-service/api/deletion-requests/ack` |
| [提交删除审批结果](deletion-review.md#提交删除审批结果) | `POST` | `/middleware-service/api/deletion-results/publish` |
| [拉取删除审批结果](deletion-review.md#拉取删除审批结果) | `POST` | `/middleware-service/api/deletion-results/pull` |
| [确认删除审批结果](deletion-review.md#确认删除审批结果) | `POST` | `/middleware-service/api/deletion-results/ack` |
| [发布文件权限调整](file-permission.md#发布文件权限调整) | `POST` | `/middleware-service/api/file-permission-adjustments/publish` |
| [拉取文件权限调整](file-permission.md#拉取文件权限调整) | `POST` | `/middleware-service/api/file-permission-adjustments/pull` |
| [确认文件权限调整](file-permission.md#确认文件权限调整) | `POST` | `/middleware-service/api/file-permission-adjustments/ack` |
| [读取入库审核附件](resource.md#读取入库审核附件) | `GET` | `/middleware-service/api/resource/ingestion-requests/{file_id}` |
| [读取删除审核附件](resource.md#读取删除审核附件) | `GET` | `/middleware-service/api/resource/deletion-requests/{file_id}` |
| [读取用户反馈截图](resource.md#读取用户反馈截图) | `GET` | `/middleware-service/api/resource/feedbacks/{file_id}` |
| [切换反馈通道开关](feedback.md#切换反馈通道开关) | `POST` | `/middleware-service/api/feedbacks/channel-switch` |
| [探测反馈通道状态](feedback.md#探测反馈通道状态) | `GET` | `/middleware-service/api/feedbacks/channel-status` |
| [提交用户反馈](feedback.md#提交用户反馈) | `POST` | `/middleware-service/api/feedbacks/publish` |
| [整批拉取当前活跃反馈](feedback.md#整批拉取当前活跃反馈) | `POST` | `/middleware-service/api/feedbacks/pull` |
| [结批确认并清理反馈批次](feedback.md#结批确认并清理反馈批次) | `POST` | `/middleware-service/api/feedbacks/ack` |
| [发布反馈处理结果](feedback.md#发布反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/publish` |
| [认领一条反馈处理结果](feedback.md#认领一条反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/pull` |
| [确认反馈处理结果](feedback.md#确认反馈处理结果) | `POST` | `/middleware-service/api/feedback-results/ack` |
| [发布创意提审包](idea-submission.md#发布创意提审包) | `POST` | `/middleware-service/api/idea-submissions/publish` |
| [认领一条创意提审包](idea-submission.md#认领一条创意提审包) | `POST` | `/middleware-service/api/idea-submissions/pull` |
| [确认创意提审包已消费](idea-submission.md#确认创意提审包已消费) | `POST` | `/middleware-service/api/idea-submissions/ack` |
| [发布创意提审处理结果](idea-submission.md#发布创意提审处理结果) | `POST` | `/middleware-service/api/idea-submission-results/publish` |
| [认领一条创意提审处理结果](idea-submission.md#认领一条创意提审处理结果) | `POST` | `/middleware-service/api/idea-submission-results/pull` |
| [确认创意提审处理结果已消费](idea-submission.md#确认创意提审处理结果已消费) | `POST` | `/middleware-service/api/idea-submission-results/ack` |
| [业务应用发布上行消息](agent-channel.md#业务应用发布上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/publish` |
| [运维平台认领上行消息](agent-channel.md#运维平台认领上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/pull` |
| [运维平台确认上行消息](agent-channel.md#运维平台确认上行消息) | `POST` | `/middleware-service/api/agent-channel/to-ops/ack` |
| [运维平台发布下行消息](agent-channel.md#运维平台发布下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/publish` |
| [业务应用认领下行消息](agent-channel.md#业务应用认领下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/pull` |
| [业务应用确认下行消息](agent-channel.md#业务应用确认下行消息) | `POST` | `/middleware-service/api/agent-channel/to-app/ack` |
| [预上传纯 PDF 临时附件](agent-channel.md#预上传纯-pdf-临时附件) | `POST` | `/middleware-service/api/agent-channel/files/upload` |
| [下载已授权的临时 PDF 附件](agent-channel.md#下载已授权的临时-pdf-附件) | `GET` | `/middleware-service/api/agent-channel/files/{file_id}` |
| [创建专题群](agent-group.md#创建专题群) | `POST` | `/middleware-service/api/agent-group/rooms` |
| [更新专题群元信息](agent-group.md#更新专题群元信息) | `PATCH` | `/middleware-service/api/agent-group/rooms/{room_id}` |
| [向专题群拉入新成员](agent-group.md#向专题群拉入新成员) | `POST` | `/middleware-service/api/agent-group/rooms/{room_id}/members` |
| [从专题群移出成员](agent-group.md#从专题群移出成员) | `DELETE` | `/middleware-service/api/agent-group/rooms/{room_id}/members/{platform_code}` |
| [解散专题群](agent-group.md#解散专题群) | `POST` | `/middleware-service/api/agent-group/rooms/{room_id}/dissolve` |
| [禁言群内业务平台](agent-group.md#禁言群内业务平台) | `POST` | `/middleware-service/api/agent-group/rooms/{room_id}/mutes/{platform_code}` |
| [解除群内业务平台禁言](agent-group.md#解除群内业务平台禁言) | `DELETE` | `/middleware-service/api/agent-group/rooms/{room_id}/mutes/{platform_code}` |
| [查询当前平台加入的群清单](agent-group.md#查询当前平台加入的群清单) | `GET` | `/middleware-service/api/agent-group/rooms` |
| [发布群消息](agent-group.md#发布群消息) | `POST` | `/middleware-service/api/agent-group/messages/publish` |
| [跨群聚合拉取未读消息](agent-group.md#跨群聚合拉取未读消息) | `POST` | `/middleware-service/api/agent-group/messages/pull` |
| [批量确认并推进群消费游标](agent-group.md#批量确认并推进群消费游标) | `POST` | `/middleware-service/api/agent-group/messages/ack` |


用户资料支持 employment_status（在职/离职）：全表注册返回逐用户状态，增量更新和登录查询响应携带当前状态；仅记录资料，不改变登录或权限判断，详见[用户 API](user.md)。

用户反馈与处理结果九个接口均已接入：运维平台开关通道、整批拉取、流式下载截图及结批清理；业务子平台探测通道、按一人一平台一批次限一条提交反馈，并按独立 FIFO 队列单条认领和确认处理结果，两条链路生命周期完全解耦，详见[用户反馈与处理结果 API](feedback.md)与[读取用户反馈截图](resource.md#读取用户反馈截图)。

创意提审与处理结果六个接口均已接入：创意园向运维平台发送多版本打包提审包，运维平台回传多阶段审核与落地结果；两条 Redis FIFO 队列各自独立维护单条认领租约、回执幂等与防重投，详见[创意提审与处理结果 API](idea-submission.md)。

主 Agent 双向消息总线八个接口均已接入：业务应用与运维平台通过全局上行队列（`to-ops`）与按目标平台隔离的下行队列（`to-app:{platform_code}`）实现应用无关线性对话与提案闭环，支持全局无映射 `message_id`、单调序号 `seq`、双阶段幂等以及纯 PDF 临时附件中转，详见[主 Agent 双向消息总线 API](agent-channel.md)。

智能业务平台多群协作通道十一个接口均已接入：基于默认全员大群 `lobby` 与运维托管专题群，支持纯 Markdown 群聊、`@` 唤醒、自发消息跳过、防回声风暴（禁言/滑窗限流/连续互 `@` 熔断）与多群保序游标拉取，详见[智能业务平台多群协作通道 API](agent-group.md)。

平台 A2A 七个接口均已接入 Redis：统一请求发布和领取，回复发布时按原请求是否携带 response_id 分流并自动完成请求；首次结果通过 replies/pull、replies/ack 聚合读取和关闭，定向单聊结果通过 direct-replies/pull、direct-replies/ack 持续领取和逐条确认，顶层窗口独立。无 requests/ack，详见[平台 A2A API](platform-a2a.md)。

删除申请及删除审批结果 publish/pull/ack 均已实现。结果按认证子平台过滤，确认后推进该平台在对应结果流中的独立进度。

五个流的 publish 均拒绝尚未确认的同业务键重复消息；申请依据 registry 的各自流进度，结果及文件权限调整依据目标子平台在对应流的进度，见[流发布去重服务](../capability/application/stream-publish-deduplication.md)。

入库请求提交、拉取与确认已实现；提交会拒绝同平台、同 source_id 的未确认重复申请，详见[发布接口](ingestion.md#提交入库请求)。registry 文件读取接口已实现。审核反馈发布、按子平台过滤的拉取及确认均已实现。启动方式见 [FastAPI 应用基础结构](../capability/application/fastapi.md)。
