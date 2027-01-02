# ARCHITECTURE.md

本文档是 CopiaClaw 的代码地图，只描述相对稳定的系统边界、目录职责、核心运行链路和架构不变量。它用于帮助贡献者判断“一个改动应该落在哪里”，不替代具体模块文档、测试规范或源码注释。

修改不熟悉的模块前，先阅读对应章节，再使用符号搜索定位具体类型、函数和路由。开发环境拓扑以 `docker-compose.yml` 为准；生产由 `docker-compose.prod.yml` 独立编排，CI 通过 `docker-compose.ci.yml` 覆盖运行命令与镜像，核心服务名保持一致。

## 鸟瞰

CopiaClaw 是一个面向 RAG、知识图谱和多智能体工作流的知识库平台。用户通过 Vue 前端管理智能体、知识库、模型、工具、Skills、MCP 与 SubAgents；前端通过 `/api` 调用 FastAPI；后端服务层协调 PostgreSQL、Redis、MinIO、Milvus、Neo4j、LangGraph 和沙盒。

普通智能体请求先在 PostgreSQL 中保存为请求和消息，再立即派发或进入线程级 FIFO 队列。派发后的 `AgentRun` 通过 Redis/ARQ 交给独立 worker 执行，运行事件写入 Redis Stream，最终状态和业务记录写回 PostgreSQL，前端通过 SSE 消费排队与运行事件。

核心开发服务包括：

- `web`：Vue 3 / Vite 前端；开发 Compose 挂载 `web/src` 并热重载，生产 Compose 以 nginx 提供构建产物。
- `api`：FastAPI API 服务；开发 Compose 挂载 `backend/server`、`backend/package` 和测试目录并热重载，生产与 CI 使用无 reload 的运行命令。
- `worker`：ARQ worker，执行已经派发的 AgentRun 与注册的 Durable Task，并周期扫描、触发用户自建 Agent 定时任务；AgentRun 与 Durable Task 分别使用 PostgreSQL 中的运行租约、任务租约收敛和恢复，定时 Agent 使用到期任务行锁、occurrence 唯一约束与 `dispatching` 状态恢复。
- `storage-migrator`：Compose 中唯一初始化当前版本 CopiaClaw 数据库 Schema 并校验版本门禁的一次性进程，同时以 root 初始化三个运行存储根目录、创建 LangGraph checkpoint 表并同步系统配置定义；API 与 worker 等待其成功后不执行建表或 DDL，仅校验 `business`/`knowledge` 两个域版本，其余内置配置、Skill、默认 Agent、模型与知识库运行时按各自职责幂等初始化。
- `sandbox-provisioner`：独立 sandbox 供给/代理服务，管理 Docker/K8s/Memory 后端 sandbox 生命周期、请求代理与空闲回收；除健康检查外要求 provisioner Bearer 认证，挂载 `user-data` 与 `skill-projections` 持久目录，Docker 后端依赖宿主机 Docker socket 且服务仅绑定本机端口。
- `postgres`：业务数据、知识库元数据、请求队列、AgentRun 与 LangGraph checkpoint。
- `redis`：ARQ 投递、运行事件、取消信号以及跨进程配置和模型缓存。
- `minio`：临时附件、知识库原始/解析对象和其他对象数据，同时作为 Milvus 的对象存储。
- `milvus`、`etcd`：向量检索及其元数据协调。
- `graph`：Neo4j 知识图谱。
- `mineru-api`、`paddlex`：通过 `all` profile 可选启动的文档解析和 OCR 服务，Compose 声明 GPU 资源需求。

## 后端代码地图

后端分成两个顶层边界：`backend/server` 是 Web 应用入口与 HTTP 适配层，`backend/package/copiaclaw` 是业务和基础设施主体。新增领域逻辑通常优先放在 `copiaclaw` 包中；路由层负责协议适配与认证上下文，当前部分 router 仍直接访问 repository 与提交事务，新增代码不得继续扩大这种实现。

### Web 与 worker 入口

- `server/main.py` 创建 FastAPI 应用、注册中间件，并将业务路由统一挂载到 `/api`。
- `server/routers` 是 HTTP 路由边界，所有路由集中在 `server/routers/__init__.py` 注册。
- `server/utils/lifespan.py` 管理 API 启动组件与状态（`security_secrets`、内置 MCP/Skills、默认 Agent、模型供应商与缓存、知识库、`sandbox_provider`）以及 PG/Redis/Neo4j/沙盒资源生命周期；其中内置 MCP 为 optional，Redis 启动 ping 为 best-effort 预热且不阻塞启动。通用 Task 只由独立 ARQ worker 执行；LangGraph checkpoint 表由 `storage-migrator` 初始化，运行时通过 `pg_manager` 获取 PostgreSQL checkpointer。
- `server/worker_main.py` 是 ARQ worker 入口，加载 `copiaclaw.services.run_worker.WorkerSettings` 并通过 `copiaclaw.services.arq_worker.run_worker` 启动；任务函数、lease/heartbeat 与周期收敛循环位于 `run_worker.py`。

CopiaClaw 只交付完整知识能力路径。API 始终注册 `external_kb`、`knowledge`、`evaluation`、`graph`、知识域 Dashboard 与 `/workspace/knowledge/*` 路由，并注册 `knowledge-base` Skill 和知识库工具；系统 discovery 向 CLI 与外部调用方宣告知识能力，Web 通过业务 API 直接使用知识能力。`storage-migrator` 初始化当前版本 knowledge schema，API 与 worker 启动时要求 business 与 knowledge 两个域都处于当前版本。聊天附件仍只在真实解析动作发生时惰性加载 parser。

### `backend/package/copiaclaw`

- `agents` 定义 LangGraph 智能体体系。`BaseAgent` 是智能体基类，`BaseContext` 是运行上下文；`buildin/chatbot` 和 `buildin/subagent` 放内置智能体；中间件栈由 `middlewares/`（Skills、SubAgent、摘要、模型输入兼容、非法工具调用校验、用量、记忆、Steer 等）、`backends/composite.py` 的文件系统中间件与 `tool_approval.py` 的审批中间件共同组装；`toolkits` 管理内置、知识库与调试工具注册；`backends` 提供 Sandbox/Composite 后端、runtime 路径、Skill 投影同步与知识库可见性解析；`skills` 与 `mcp` 管理扩展能力及其运行时加载。
- `workspace` 是持久化 UserWorkspace Owner。`paths.py` 定义 uid、宿主根以及 `Project.workdir_path` 使用的 `projects/<managed-name>` 命名、校验与分配规则；`filesystem.py` 基于 `utils/paths.py` 的 no-follow fd 原语实现 `Workspace` 授权文件边界；`workdir.py` 提供以一个 Project 为根的持久化视图；`preview.py` 拥有 UserWorkspace 文件预览和 runtime 本地 Office 缓存。Agent Backend 单独拥有 `/home/gem/...` runtime 路径。
- `services` 是用例层。智能体主链路重点分为请求接入与排队、Run 生命周期、运行时配置、worker 执行和 SubAgent 调用；聊天历史、附件、工作区、文件预览、知识型后台任务、定时 Agent、认证和观测等跨模块流程也从这里找入口。
- `repositories` 集中封装主体业务对象的 PostgreSQL 访问，包括用户/部门/项目、Conversation、知识库元数据、AgentRun/Request/输出与审计、Task 和定时 Agent 等；扩展子包保留各自的 repository（如 `agents/skills/repository.py`、`models/providers/repository.py`），MCP 与部分模型/Skill 服务当前仍直接访问 ORM。路由不应绕过 repository 直接拼装持久化逻辑。
- `permissions` 封装 Agent、Skill 与知识库共享资源的角色上限、共享范围解析和授权原语（`resource_permission.py`）；最终授权仍由请求依赖与 repository 可见性查询执行。
- `storage/postgres` 管理 SQLAlchemy 模型、业务连接池和 LangGraph checkpoint 连接池。
- `storage/redis` 管理同步/异步 Redis 客户端和 ARQ 连接参数；业务 key、事件格式和缓存语义留在各自服务中。
- `storage/minio` 管理对象上传、下载和临时文件访问。
- `storage/neo4j` 管理共享 Neo4j Driver、生命周期和图查询辅助。
- `knowledge` 是知识库、文档解析、评估和图谱领域。`runtime.py` 暴露运行时知识库管理器；`eval/` 承载评估用例与任务 Handler；`preview.py` 拥有 Knowledge metadata、MinIO 原始对象读取和 MinIO Office PDF 缓存；`cache.py` 提供知识库运行配置的 Redis 缓存；`implementations` 放 Milvus、Dify、Notion 和只读连接器；`parser` 按 capability 惰性加载底层 OCR/文档解析器（业务入口为 `services/ocr_service.py`，负责配置解析）；`chunking` 管理分块策略；`graphs` 管理图谱抽取、Milvus 图向量，并通过 `storage/neo4j` 读写图谱结构；图谱 HTTP API 仅面向 Milvus 知识库。
- `models` 封装 chat、embedding 和 rerank 模型适配；`models/providers` 使用 PostgreSQL 保存模型供应商，API 启动或供应商 CRUD 后尽力重建 Redis 全量模型缓存，worker 只读缓存并受短 TTL 进程内缓存影响，重建/读取失败采用日志降级。
- `config` 区分系统级配置和用户级配置。PostgreSQL 持久化系统配置和用户配置；仅系统配置使用带版本失效的 Redis 短缓存（300s，敏感字段不缓存），用户配置每次直接读取 PostgreSQL。
- `utils` 存放跨模块共享的轻量基础工具（日志、时间、SSE、路径、上传、认证、图片等辅助）；`filepreview.py` 提供不依赖存储、领域或 HTTP 的格式识别、文本渲染和 Office 转换原语。

### 后台任务

项目中存在三套领域状态不同、但共享 PostgreSQL 事实源的后台机制，不应合并状态模型：AgentRun 与 Durable Task 通过 Redis/ARQ 投递唤醒，用户定时 Agent 由 worker 周期扫描 PostgreSQL 到期行触发，再复用统一 AgentRun 链路。

- AgentRun：拥有 Conversation、Message、LangGraph interrupt、线程 FIFO 和 execution tree 语义；Run 表维护聚合状态、`output_message_id` 输出指针与当前 lease，Attempt 表维护每次执行的 owner/lease/终结事实，输出消息在 `messages` 表。
- 用户定时 Agent：任务定义和 occurrence 独立持久化；worker 锁定到期任务后复用统一 AgentRun Request/Run 链路，排队与执行状态仍由 AgentRunRequest 和 AgentRun 拥有。
- Durable Task：覆盖知识库入库、解析、索引与图谱构建，虚拟目录迁移，以及数据集生成与 RAG 评估。提交方只持久化 Task 事实（类型、名称、`payload`、超时、去重键等；`handler_version` 由 `Tasker` 按 registry 固化），不执行 Handler；`worker` 从 registry 惰性加载领域 Handler，并通过 Task 行的唯一 owner、heartbeat 和 lease 执行。知识文件中间态记录 `processing_task_id`/`processing_owner`，失联 failure hook 按 Task 终态收敛文件错误态；PG pending 行由启动与周期 publisher 补发。Durable Task 全局 PG running 上限为 4（代码常量，经 advisory lock 计数）；在 Compose 默认 `ARQ_MAX_JOBS=140` 下不会占满与 AgentRun 共享的执行槽。

测试代码位于 `backend/test`，按 `unit`、`integration`、`e2e` 分层。新增或修改后端行为时，测试应放在最能覆盖真实风险的层级。

## 前端代码地图

前端是 Vue 3 + Vite 应用，业务入口集中在 `web/src`。

- `main.js` 创建 Vue 应用、安装 Pinia/Router/Ant Design Vue 并挂载，`App.vue` 是根组件。
- `router` 定义公开首页、登录、OIDC 回调、CLI 授权、智能体对话、工作区、智能体管理、扩展（含知识库/评估/MCP/Skill 详情）和仪表盘路由，并负责认证、管理员和超级管理员守卫；定时任务作为智能体管理页的内嵌标签。
- `apis` 是后端接口封装边界。新增接口应在这里定义，复用 `base.js` 的请求、鉴权和错误处理；SSE 流式接口使用裸 `fetch` 读取事件流，当前少量组件的文件上传 XHR、受保护图片 blob 拉取与外部公共 API 调用是例外，新增代码不要继续扩大。
- `stores` 保存用户、智能体配置、主题、知识库、线程、项目、后台任务等跨页面状态。
- `views` 主要放页面级入口，`components` 主要放可复用界面块；少量路由详情页位于 `components/extensions`，部分 `views`（如数据库与定时任务页面）作为其他页面的内嵌面板使用。智能体对话的主要交互位于 `AgentChatComponent`，由 `AgentView` 负责页面组合。
- `composables` 封装请求排队、Run SSE/流式消息状态机、审批、线程状态、提及和其他可组合逻辑；SSE 传输位于 `apis/agent_api.js`，帧解析与主 Run 状态机在 `useAgentRunStream.js`，Request 排队在 `useAgentRequestQueue.js`，SubAgent 线程与知识库虚拟目录迁移各有独立 SSE 消费入口。
- `utils` 放不依赖 Vue 组件的复用逻辑与展示辅助，包括流式消息合并、Run 断点恢复、滚动控制、审批/线程/项目辅助等；全局样式集中在 `assets/css`，颜色和基础规范优先复用 `base.css`。

`/` 是公开首页；登录后的核心对话页与主工作台是 `/agent`，个人空间页面是 `/workspace`。`/extensions` 对所有登录用户开放，其中 Skills 对普通用户可见，知识库、工具和 MCP 管理能力仅管理员可见；Dashboard 仅超级管理员可访问。后端权限检查始终是最终边界，前端守卫只负责页面体验。

## 智能体运行链路

一次普通智能体请求经过以下边界：

1. `AgentChatComponent`（含输入区、附件弹窗、模型与审批选择器）收集文本、图片、附件、模型与审批配置；`AgentView` 负责页面组合、`thread_id`/`agent_id` 路由同步与智能体切换。
2. `web/src/apis/agent_api.js` 调用 `POST /api/agent/runs`。
3. `server/routers/agent_router.py` 做认证/协议适配与 resume 分流；`run_submission_service` 校验智能体可见性并解析 Project Workdir，再交给 `agent_request_queue_service.intake_request`。
4. 服务在同一数据库事务中创建用户消息和 AgentRunRequest，并按用户、智能体和线程检查活跃 Run 与 FIFO 队头；支持 `enqueue`、`reject`、`steer` 策略，`steer` 仅支持主会话 Chat/Channel，优先于普通 FIFO 并在模型安全点让当前运行结束。
5. 请求可以立即派发、进入等待队列或按 `reject` 策略拒绝（仅在已有活跃 Run 或排队队头时拒绝）；失败/取消后的线程队列进入 `paused` 需人工 continue；只有数据库提交成功后才向 ARQ 投递 Run。
6. `worker` 中的 `run_worker` 使用进程 identity 与每次执行唯一 owner token 取得 AgentRun lease 并创建 Attempt；未取得 ownership 的重复任务不会执行。执行前先固化 write-once run manifest（配置与 Skill 快照），heartbeat 在独立事务中续租，再加载智能体配置和运行上下文执行对应 LangGraph。Langfuse 启用时，当前 lease owner 在模型流开始前按 `request_id` 预生成并固化 trace ID；Model/Tool 审计行只在 start/terminal 使用受 lease 保护的短事务，delta 期间不写 PostgreSQL（Run 阶段时间点与 Redis Stream 仍会更新）。远端观测不拥有 Run 终态。
7. 智能体通过 middleware 组合 UserWorkspace 中的当前 Workdir、只读共享 Skills、MCP、SubAgent、审批、摘要和工具能力；根 Chatbot 在默认审批模式下挂载 `HumanInTheLoopMiddleware`，子 Agent 不挂审批而按默认策略隐藏并拒绝敏感 backend 工具（`always_trust` 才放开）。根 Agent 与子 Agent 共享同一个 runtime 和 Workdir；Sandbox 的远程实例不在 Run 启动时预创建，只在首次 Sandbox-backed 文件或命令操作时按同一 runtime scope 惰性创建（provider 单例与配置/token 校验在 backend 构造期完成），模型工具层的失败在该操作处显式返回。知识库能力主要由内置 `knowledge-base` Skill 及其依赖工具按需开放，`context.knowledges` 作为可见知识库白名单。
8. Run 事件写入 Redis Stream；取消先提交 PostgreSQL durable 状态，再通过 Redis key 轮询快速提示，worker 轮询 PostgreSQL 状态兜底，不使用 Pub/Sub。AgentRun、消息投递状态、阶段时间点、Model/Tool 审计和最终结果写入 PostgreSQL；Run 阶段耗时从 PostgreSQL 时间点统一派生，Model/Tool 审计 `duration_ms` 由进程内单调时钟记录，不把 Redis 事件或客户端观察值当作历史事实。运行中的 Model AIMessage 与 ToolMessage 分别使用 `model_audit`、`tool_audit` 类型，初始不进入普通历史、Memory、Dashboard 消息计数或最终输出；终态 State 按稳定 operation ID reconcile，Model 声明的 pending ToolCall 保留审批兼容（终态对账后含 ToolCall 的 `model_audit` 行可按受控条件投影到历史与 Memory 的 `include_tools` 读取），正常执行路径下工具开始后的 effective input、输出、错误和状态只由 ToolMessage 单向覆盖（终态收敛与审批中断保留为单独例外）。完成或无工具中断时，同 Run 最后一条 AIMessage 由 `output_message_id` 发布并转为普通 `text`；含 pending tool_calls 的审批中断保留 `model_audit` 类型并绑定 `output_message_id`。调试面板通过权限受控的独立审计读接口读取 Model/Tool 最新有界时间线，并按 Message ID 或 `(run_id, role, operation_id)` 与 SSE 投影合并，不改变普通 History 契约。任何 assistant Message 写入前先在 Run 行锁内验证当前 attempt；最终对账/发布、output 绑定和 `completed` 同事务提交。worker 失联后，过期 lease 会幂等收敛为带 `worker_lease_expired` 原因的 `failed`，残留 running Model/Tool 审计收敛为 `abandoned`。该失败只证明执行 ownership 已丢失，外部副作用仍需按 at-least-once 语义核对。
9. 前端在排队阶段消费 Request SSE，派发后切换到 Run SSE，并根据数据库状态处理断线恢复和终态补偿。
10. Conversation 在应用层保存不可变的 `project_id`，每个 Project 一期绑定一个 `workdir_path`，多个 Project 可以共享同一路径。Conversation 不保存 `workdir_path` 中间态。新 managed Project 由服务端分配 `projects/YYYY-MM-DD_HH-MM-SS_<project-id-prefix>[-N]` 路径并在 Conversation/请求绑定时按需物化目录，既有 `projects/<uuid>` 继续有效；linked Project 可绑定当前 uid UserWorkspace 下除根目录外任意经过 no-follow 校验的已有目录。selectable Project 支持重命名；删除在同一事务中软删除 Project 与全部 Conversation，但不删除或修改 Workdir 字节。Workspace tree 默认仅展示 `/projects` 下属于 active selectable Project 的目录子树，隐藏 implicit、deleted 与尚未归属 Project 的匿名目录；创建/绑定 Project 的目录选择场景可通过 `include_unbound_project_dirs=true` 显式展示未归属目录。业务 UserWorkspace 宿主路径由 `copiaclaw.workspace` 拥有，共享/投影 Skill 宿主根由 `agents/skills` 拥有，底层 no-follow fd 原语来自 `utils/paths.py`；统一 Workdir resolver 通过 Project 为 Viewer、附件、Artifact、Run 和 SubAgent 提供同一持久路径。Agent Backend 单独把该路径映射为 `/home/gem/user-data/...` runtime 路径。目录的持久 POSIX 字节是 Agent 文件、附件、Viewer 和 artifact 的实时事实源，`uploads/outputs` 只是按需创建的目录约定。Run 终态在 execution tree 共享 runtime scope 空闲后释放 runtime 进程并保留 Workdir，清理失败持久化重试；SubAgent 终态不单独清理。

审批或人机输入产生的 resume 请求会从 LangGraph checkpoint 恢复，并创建新的 AgentRun；它不重新进入普通消息 FIFO 接入流程。SubAgent Run 同样直接创建 AgentRun 并投递 ARQ，不经过普通消息 FIFO。

## 架构不变量

- Docker Compose 是开发环境的事实来源。开发时先检查容器、日志和热重载，不默认要求本地裸跑服务。
- HTTP 路由保持薄；新增用例流程优先放在 `copiaclaw.services`，主体业务持久化查询放在 `copiaclaw.repositories`；模型、Skill、MCP、配置等领域保留各自访问层，现有 router 直接访问 repository/提交事务及直达 ORM 的例外不得继续扩大。
- 请求接入与 Run 执行是两个阶段：先提交 PostgreSQL 事实，再投递 ARQ，不能让队列消息先于数据库状态可见。
- 同一用户、智能体和线程的普通请求通过 FIFO 队列串行派发；`steer` 请求优先并于模型安全点提前结束当前运行；失败/取消后的线程队列进入 `paused` 需 continue；排队请求与运行中的 Run 使用不同状态模型和 SSE。
- PostgreSQL 保存业务事实状态；Redis 承担投递、事件、取消和缓存，不作为 AgentRun 最终状态的唯一来源。
- `pending` Run 是持久化投递意图；`running` / `cancel_requested` Run 必须由唯一 attempt lease 拥有。Heartbeat 只能由当前 owner 续租，终态或 retry release 清除 lease，过期 ownership 不能被另一个执行者静默接管，由 reconciliation 收敛为 `failed`（`worker_lease_expired`）。
- Run 结果以 `output_message_id` 指向的同 Run assistant 消息为权威；只有历史 `completed` Run 可在缺少指针时兼容读取同 conversation、相同 `run_id` 的 assistant 消息，禁止从未完成或相邻 Run 猜测输出。
- `/api/system/health` 只表达 API 进程 liveness；Compose 以 `/api/system/ready` 判断启动完成、PostgreSQL/Redis 可用且存在完成启动的兼容 worker。`/ready` 同时合并 API 启动组件状态：required 组件失败导致 503，optional 组件失败使响应 `degraded`；worker 侧通过短 TTL ARQ 消费健康、AgentRun lease reconciliation 与 Durable Task reconciliation 三组 Redis 健康租约参与 readiness，持久 key、超长 TTL、错误 Redis DSN 或持续无法收敛失联执行都不能维持 readiness。业务正确性仍由真实链路测试证明。
- CopiaClaw 数据库 Schema 只由 `storage-migrator` 在 PostgreSQL advisory lock 内初始化当前版本并记录 business/knowledge 域版本；API 与 worker 不建表或执行收敛 DDL，并在任一域版本缺失或不等于当前版本时拒绝启动（开发种子脚本 `backend/scripts/seed_initial_users.py` 为已知例外）。
- 内置 Skills 是默认 Agent shipping contract 的 required 组成，API/worker 通过 PostgreSQL advisory lock 串行同步，失败阻止启动；内置 MCP 定义是 optional，API 侧失败记录为可观测 `degraded`（worker 侧目前仅记录错误日志），不得被组件内部静默吞掉。
- Department、User 与强制 OperationLog 在同一事务提交；当前仅初始化/创建部门管理员走 `identity_admin_service`，部分用户、部门与 API Key 路由仍直接操作 repository 并提交事务。API Key 由服务端主密钥和客户端幂等 ID 确定性派生，只保存 hash 与展示前缀，不保存完整明文；原始创建意图使用不可变指纹校验，撤销保留 request-id tombstone，同一请求可恢复响应但不能复活已撤销凭据。
- 前端 API 调用集中在 `web/src/apis`，组件不要散落拼接普通 HTTP 接口。
- 智能体能力通过 context、middleware、toolkits、Skills、MCP 和 backends 组合；不要把知识库、沙盒或扩展逻辑硬编码进单个页面或路由。
- Skill 的依赖工具只有在对应 Skill 被显式预加载或动态激活后才对模型开放；基础工具与受 Skill 门控的工具保持边界。
- Shipping 进程始终装配知识库、图谱和评估能力；解析器等只服务实际动作的重运行时继续保持惰性加载。
- 文件边界使用三类业务跨层路径：数据库中的 Project `workdir_path`、Viewer 当前 scope 相对 `/foo`、Agent/artifact runtime 绝对路径（默认 `/home/gem/user-data/...`，可由 `SANDBOX_VIRTUAL_PATH_PREFIX` 配置）；此外只读共享 Skills 根 `/home/gem/skills` 作为独立的只读 runtime 路径存在，个人 Skill 位于 user-data 的 `agents/skills`。宿主 `Path` 由 `copiaclaw.workspace`（业务 UserWorkspace/Workdir）、`agents/skills`（共享/投影 Skill 根）或 `copiaclaw.storage_bootstrap`（运行根初始化）内部持有，普通 Service/Repository 不得取得。
- 沙盒挂载 uid 的整个 User Data 根为可写、共享 Skills 投影根为只读；当前 Project Workdir 是 User Data 下的子路径，用于 runtime scope、身份与目录校验，不是文件系统隔离边界。个人 Skill 保存在 UserWorkspace 的 `agents/skills`，共享与内置 Skill 才投影到只读 `/home/gem/skills`。Sandbox 的惰性创建不得绕过 runtime scope、uid、Workdir 或 generation 校验，Run 终态仍清理 runtime 进程并保留 Workdir。用户可见路径、对象存储 URL 与宿主机真实路径不能混用。
- 面向用户和外部系统的输入在边界校验；内部服务优先依赖已有类型、事务和仓储约束，避免用静默回退掩盖设计错误。

## 跨切面关注点

- **配置**：Compose 和 `.env` 提供部署配置；管理员系统配置、用户配置与模型供应商以 PostgreSQL 为持久化 Owner；系统配置使用带版本失效的 Redis 短缓存，模型供应商缓存依赖显式重建与短本地缓存，用户配置直接读取 PostgreSQL。
- **权限**：前端路由和页面标签提供体验级约束，FastAPI 认证依赖、service 权限解析与 repository 可见性查询共同提供最终授权。
- **状态与存储**：PostgreSQL 保存请求、Run、消息、Conversation 的 `project_id` 与 Project 的 `workdir_path`、业务和知识库元数据，也是 LangGraph checkpoint 的唯一 Owner。Redis 保存短期事件、取消信号、ARQ 和跨进程缓存；每个用户的 UserWorkspace 拥有 Workdir 与个人 Skill 字节，MinIO 继续拥有知识库与临时上传对象。
- **文档处理**：Agent 附件确认后进入实时 Project Workdir；知识库上传（只读连接器除外）仍先进入对象存储和文件元数据边界，再经过解析、分块和知识库实现。解析器按 capability 实例化、分块 presets 可切换，知识库实现按工厂注册。
- **观测与调试**：优先通过 Compose service 查看 `api`、`worker` 和相关依赖日志；Langfuse 集中在服务层和 AgentRun 上下文；SSE 问题按链路区分：Run SSE 同时检查 Redis Stream 事件与 PostgreSQL 终态，Request SSE 检查 PostgreSQL 请求状态与队列位置，知识库虚拟目录迁移 SSE 基于任务状态。
