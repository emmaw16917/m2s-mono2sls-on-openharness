# 架构设计先验种子：交互、异步消息、编排与实时推送（B2 Interaction）

> **状态**：基线初稿（2026-12-14，对应 `hybrid-migration-pipeline-design.md` §4.2 B2）
> **范围**：仅覆盖 **交互方式（单位间调用边属性、多步编排与客户端实时推送）** 决策维度，候选枚举严格限定为 §4.2 B2 已确认集合：
> - **同步调用**：`sync-http`、`sync-sdk`（如 `lambda:Invoke`）
> - **异步消息/事件**：`sqs`、`sns`、`eventbridge`、`s3-event`、`scheduler`（EventBridge Scheduler）
> - **多步/长流程编排**：`step-functions`（Standard / Express）、`lambda-durable`（Lambda Durable Functions，兑现 H4）
> - **客户端实时推送（按 A1 条件触发）**：`realtime-push`（原生 WebSocket → API Gateway WebSocket API 或 ALB → Fargate/EC2；Socket.IO 等自定义协议受 H3 约束走 ALB → Fargate/EC2；SSE → ALB 或流式 Lambda）
> - **单体内部触发 ④（Branch by Abstraction）**：调用方为留存单体的 `sync-sdk` / `sync-http` / `sqs` / `eventbridge`（边标 `origin=monolith`）
> **已排除**：`AWS AppSync` 不纳入常规枚举（仅当 A1 检出单体对外契约原本就是 GraphQL 时作为特例入口候选）；`Amazon MQ` / `Amazon MSK` / `Kinesis Data Streams` / `Data Firehose` / `Managed Flink` / `MWAA`（非 H2 常规单体迁移默认枚举，仅在原单体已重度依赖 Kafka/RabbitMQ 或流分析时按需补充）；H1（多 Region/跨账号事件复制）、H6（灰度切流/双写同步）以及 D 阶段细粒度批大小/轮询参数调优。
> **冲突处理原则**：来源冲突以最新文档为准（2026-11-27 Lambda Developer Guide & Step Functions Developer Guide > 2026-11-24 Application Integration Decision Guide > 2026-09 Serverless Decision Guide > 2025-11 SQS/SNS/EventBridge Decision Guide > 2022 Serverless Lens）；被取代的旧建议仅记入 `被取代的旧出处` 备查。
> **资料简称**：`merged v2` 指 `aws architecture reference (merged v2).md`（`interaticions.md` 正文已完整合入其 §3，行号统一锚定 `merged v2`）；`lambda-dg-kb/...` 与 `step-functions-dg-kb/...` 指同目录下对应知识库文件；`modernization-decomposing-monoliths.pdf` 指本地同目录 PDF。

---

## 一、种子条目总览（共 16 条）

| ID | 核心判断（简述） | 关联 B2 交互候选 | 共现维度 |
| --- | --- | --- | --- |
| SEED-INTER-01 | 同步调用仅限需立即结果且不超入口超时，禁止长同步调用链 | `sync-http` / `sync-sdk` | 计算形态、被路由的方式 |
| SEED-INTER-02 | 无需立即响应的后台/跨服务任务 → 优先异步中介解耦，拒绝共享数据库传消息 | `sqs` / `sns` / `eventbridge` / `s3-event` | 计算形态、数据层 |
| SEED-INTER-03 | 点对点缓冲、削峰填谷与保护受限下游 → 优先 `sqs`（标准 vs FIFO、按类分队列） | `sqs` | 计算形态、拆分粒度 |
| SEED-INTER-04 | 一对多并行扇出与低延迟广播 → 优先 `sns`（配合 `sns → sqs` 与订阅过滤） | `sns` / `sqs` | 计算形态 |
| SEED-INTER-05 | 基于事件体内容的复杂路由与多源事件总线解耦 → 选 `eventbridge`（权衡延迟与无序） | `eventbridge` / `sns` / `sqs` | — |
| SEED-INTER-06 | 对象上传/变更触发的媒体/文件流水线 → 优先 `s3-event`（须防同桶写回递归） | `s3-event` / `sns` / `sqs` / `eventbridge` | 计算形态、数据层 |
| SEED-INTER-07 | 定时批处理与按实体动态定时任务 → 优先 `scheduler`（防并发重入） | `scheduler` | 计算形态 |
| SEED-INTER-08 | 多步流程、长等待与 Saga 补偿 → 用编排层替代函数同步链式调用 | `step-functions` / `lambda-durable` / `sync-sdk` | 计算形态、拆分粒度 |
| SEED-INTER-09 | 多步编排选型：代码优先与长等待/回调选 `lambda-durable`，多服务原生集成/可视化选 `step-functions` | `lambda-durable` / `step-functions` | 计算形态 |
| SEED-INTER-10 | Step Functions 类型选择：超 5 分钟/精确一次/审计选 Standard，高吞吐短时幂等选 Express | `step-functions` | — |
| SEED-INTER-11 | Step Functions 硬边界：超 256 KB 载荷走 S3 ARN，等待用 `.sync`/回调而非轮询 | `step-functions` | 数据层 |
| SEED-INTER-12 | 纯透传无自定义业务逻辑的集成 → 优先托管直连集成，省去胶水 Lambda | `sqs` / `step-functions` / `eventbridge` | 计算形态、被路由的方式 |
| SEED-INTER-13 | 异步与 ESM 消费者可靠性底线：幂等、DLQ、SQS 可见性超时 ≥6×、部分批失败与载荷上限 | `sqs` / `sns` / `eventbridge` / `s3-event` / `sync-sdk` | 计算形态、数据层 |
| SEED-INTER-14 | 客户端实时推送（`realtime-push`）：按 A1 检出协议分流（WebSocket / Socket.IO / SSE），AppSync 默认排除 | `realtime-push` | 计算形态、被路由的方式 |
| SEED-INTER-15 | 单体内部调用或强耦合上下文无法边界拦截 → 用 ④ 单体内部触发（`origin=monolith`） | `sync-sdk` / `sync-http` / `sqs` / `eventbridge` | 是否拆出、被路由的方式 |
| SEED-INTER-16 | 面对高突发流量与受限下游 → 交互层联合队列削峰、并发上限与单层退避重试防过载 | `sqs` / `sync-http` / `sync-sdk` | 计算形态 |

---

## 二、交互与编排先验种子条目

### SEED-INTER-01
- **维度标签**：`交互方式`、`计算形态`、`被路由的方式`
- **服务标签**：`sync-http`、`sync-sdk`（`lambda:Invoke`）、`API Gateway`、`Lambda Event Functions`
- **情境**：两个已拆分单位之间存在调用依赖，需要决定是否采用同步请求/响应，或单体拆分后出现了多层同步级联调用（例如函数 A 同步调用函数 B、B 再同步调用函数 C）。
- **倾向**：仅当调用方在当前请求路径上**必须立即获得返回结果**，且整条同步链路耗时严格小于上游入口超时（API Gateway REST 29 秒 / HTTP 30 秒）时，才选用 `sync-http` 或 `sync-sdk`；避免超过 2 跳的同步依赖链，禁止用同步调用链承载长等待任务（转向异步消息或编排）。
- **理由**：同步调用会建立强时间耦合（调用方与被调方必须同时可用），串行链路的可用性等于各跳可用性之乘积（例如 4 跳 99.9% 串联后整体上限降至约 99.6%），任一节点抖动或超时即拖垮整条请求；且 `lambda:Invoke` 同步调用失败时 Lambda 不自动重试，须由调用方设定显式连接/请求超时并在**单一层**执行重试（多层叠加重试会诱发重试风暴）。
- **出处**：`merged v2` §3 REL04-BP01（L1161、L1174）、REL05-BP03（L1479、L1484）、REL05-BP05（L1572）、SL Reliability-Foundations（L1664、L1672）；`lambda-dg-kb/02-design-playbook.md` §2.3（L71）、§3.2（L86、L92）、§4（L108）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §2（L25–37，引 DG pp.1152–1155、p.1205、pp.1402–1403）。

### SEED-INTER-02
- **维度标签**：`交互方式`、`计算形态`、`数据层`
- **服务标签**：`sqs`、`sns`、`eventbridge`、`s3-event`
- **情境**：客户端或上游服务在主请求中只需确认任务已受理，后续副作用（如缩略图生成、异步索引、审计/通知发送、报表生成）允许在 C4 规定的异步时间界限内完成。
- **倾向**：优先通过持久化异步中介（`sqs` / `sns` / `eventbridge` / `s3-event`）解耦生产者与消费者，而非同步阻塞等待；同时明确禁止两个独立单位通过“共享数据库表轮询”来传递跨服务消息。
- **理由**：异步中介消除了时间耦合，可显著降低同步 HTTP 响应延迟并将下游故障隔离在单一边界内，使各组件独立扩缩；通过共享数据库传消息会重新引入紧耦合与锁争用，阻碍独立演进。权衡点在于中介会增加轻微投递延迟、额外组件运维面以及至少一次投递（at-least-once）下的幂等要求。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L590、L664、L742）、§3 REL04-BP01（L1165、L1167）、REL04-BP02（L1186、L1191、L1203、L1260）、SL Reliability-Foundations（L1664–1668）；`lambda-dg-kb/02-design-playbook.md` §3.2（L92–94）。

### SEED-INTER-03
- **维度标签**：`交互方式`、`计算形态`、`拆分粒度`
- **服务标签**：`sqs`、`Lambda Event Functions`
- **情境**：需要将异步工作负载点对点交付给单一类消费者处理，存在明显流量尖峰需要缓冲削峰，或消费者下游（如数据库、遗留单体、外部 API）吞吐受限、需要消费者自主控制拉取与消费速率。
- **倾向**：优先选用 `sqs` 作为内部缓冲层（置于 API 或服务之后，不直接向外部客户端暴露）：默认选 **Standard 队列**（最高吞吐与成本效率），仅当业务强依赖按组严格保序或 5 分钟去重窗口时选 **FIFO 队列**；不同复杂度或超时特征的任务拆分为独立队列，不混用单一队列。
- **理由**：SQS 采用消费者主动拉取（pull）模型并持久化消息（默认 4 天、最长 14 天），能在流量尖峰或消费者短暂故障时无损缓冲任务；Lambda ESM 原生集成 SQS，支持批量拉取、按需限流并发与部分批失败重试。若所有任务混用一条队列，慢任务积压会饿死快任务；非严格保序场景盲目使用 FIFO 队列，则会在积压时让过期旧消息阻塞新到达的时效性请求。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L616、L738、L801）、§3 REL04-BP02（L1231–1255、L1264）、REL05-BP04（L1505–1508、L1520–1524、L1529）、Choosing an AWS application integration service（L1794、L1799）、SQS/SNS/EventBridge?（L2286–2293、L2305、L2320、L2335）；§8 SL Step Functions（L5416–5426）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §4.2（L69、L72）、§7.2（L134–137，引 DG p.1906）。

### SEED-INTER-04
- **维度标签**：`交互方式`、`计算形态`
- **服务标签**：`sns`、`sqs`、`Lambda Event Functions`
- **情境**：单个业务事件（如订单确认、媒体上传完成）需要同时广播给多个彼此独立的下游消费者并行执行，且强调高吞吐与低投递延迟。
- **倾向**：选用 `sns` 实现主题式一对多扇出（pub/sub）；当各下游消费者需要各自独立的缓冲削峰、离线持久化、独立重试节奏或 DLQ 时，采用 **`sns` → 多条 `sqs` 队列** 的标准扇出组合；并优先使用 SNS 订阅过滤策略（subscription filter policies）在主题层过滤无关消息，而非把全量消息推给消费端 Lambda 再在代码里丢弃。
- **理由**：SNS 为推送（push）模型，原生适合高吞吐一对多扇出，但**本身不持久化消息**；将 SQS 订阅至 SNS 主题可兼具并行广播与每消费者独立缓冲/容错能力；SNS 订阅过滤（支持属性过滤及 FIFO 主题内容过滤）可显著削减无效 Lambda 调用次数与费用。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L617、L738、L801、L805）、§3 REL04-BP02（L1256、L1265）、Choosing an AWS application integration service（L1809）、SQS/SNS/EventBridge?（L2286–2292、L2309、L2324、L2350）；§10 SL Direct integrations（L9358–9365）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §7.3（L141–143，引 DG p.1980）。

### SEED-INTER-05
- **维度标签**：`交互方式`
- **服务标签**：`eventbridge`、`sns`、`sqs`
- **情境**：系统存在多个独立事件生产者与多类消费者，需要根据事件体（JSON payload）的深层字段做复杂内容过滤与动态路由，或需要接入 AWS 服务事件/第三方 SaaS 事件、集中式 Schema 契约及事件归档重放，且业务可容忍轻微路由延迟与事件无序。
- **倾向**：选用 `eventbridge` 事件总线（需为下游削峰时采用 `eventbridge` → `sqs` 组合）；若业务对端到端投递延迟高度敏感，或需要严格的 FIFO 消息顺序保证，则改选 `sns` + `sqs`（FIFO）。
- **理由**：EventBridge 提供强大的内容模式匹配规则、集中路由、事件归档/重放与默认 24 小时 / 最多 185 次带抖动重试，实现生产者与消费者完全互不知晓；但 EventBridge **不提供任何消息顺序保证**、不持久化实时事件，且相比 SNS/SQS 会引入额外的事件路由延迟。
- **出处**：`merged v2` §1 Event-driven architectures（L538–549）、Choosing an AWS serverless service（L618、L738、L801）、§3 REL04-BP02（L1216–1228、L1257、L1263）、Choosing an AWS application integration service（L1797、L1809）、SQS/SNS/EventBridge?（L2286–2293、L2313、L2328、L2339、L2354）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §7.11（L186，引 DG pp.1403–1404）。

### SEED-INTER-06
- **维度标签**：`交互方式`、`计算形态`、`数据层`
- **服务标签**：`s3-event`、`sns`、`sqs`、`eventbridge`、`Lambda Event Functions`
- **情境**：文件或媒体处理类单体（如 Immich）在用户上传或删除对象存储文件后，需要自动触发缩略图生成、元数据提取、转码或索引更新等异步流水线。
- **倾向**：优先直接由 `s3-event`（S3 Event Notifications）异步触发后台处理：单一无缓冲消费者可直连 `Lambda Event Functions`；存在多类并行衍生处理或突发上传尖峰时，经 `s3-event` → `sns` / `sqs` / `eventbridge` 分发缓冲。必须通过前缀/后缀过滤或将衍生输出写入独立前缀/独立桶，严防“S3 → Lambda → 同桶同前缀写回”引发递归循环。
- **理由**：利用存储层原生事件触发（Use events to trigger transactions）可彻底把上传接口与重耗时媒体处理解耦，无需在上传路径编写同步调用或轮询调度；未做读写隔离的同桶写回会反复触发新事件，造成递归调用风暴与失控账单。
- **出处**：`merged v2` §1 Design principles（L280）、Choosing an AWS serverless service（L590、L633、L678、L736、L805）、§3 SL Reliability-Foundations（L1641）；§8 SL Step Functions（L5367）；`lambda-dg-kb/02-design-playbook.md` §5.1（L118）、§7（L157）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §6（L103）、§7.1（L128–130，引 DG p.1207、p.1831）。

### SEED-INTER-07
- **维度标签**：`交互方式`、`计算形态`
- **服务标签**：`scheduler`（EventBridge Scheduler）、`Lambda Event Functions`、`step-functions`
- **情境**：单体包含周期性后台批处理（如日志清理、定期汇总、索引重建），或需要为每个业务实体（订单、账户、会话）按特定时间/时区创建一次性延迟触发任务（如超时取消、到期提醒）。
- **倾向**：优先使用 `scheduler`（EventBridge Scheduler）触发 `Lambda Event Functions` 或 `step-functions` 工作流，替代常驻 EC2/容器内的 cron 守护进程或用 Lambda 定时轮询；对于批处理作业，必须在调度窗口与任务逻辑中防止同一作业并发重叠运行。
- **理由**：EventBridge Scheduler 原生支持 cron、固定速率（rate）、一次性动态计划与每任务独立时区，可弹性扩展至海量调度计划并内置重试控制与 AWS 服务直连，消除常驻调度节点的空闲固定成本；缺乏防重入控制的批作业重叠执行会损坏或重复产出结果。
- **出处**：`merged v2` §3 REL04-BP01（L1146、L1152、L1169、L1176）、Choosing an AWS application integration service（L1902）；`lambda-dg-kb/02-design-playbook.md` §1（L38）、§5.1（L128）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §6（L115）、§7.11（L187–188，引 DG p.1710）。

### SEED-INTER-08
- **维度标签**：`交互方式`、`计算形态`、`拆分粒度`
- **服务标签**：`step-functions`、`lambda-durable`、`sync-sdk`、`Lambda Event Functions`
- **情境**：业务流程跨越多个服务或步骤，包含条件分支、并行扇出、跨服务失败回滚（Saga 补偿），或包含长时间等待（外部回调、人工审批、超过单次同步超时或 30 分钟 Event Functions 上限的离散步骤）。
- **倾向**：使用专用编排层（`step-functions` 或 `lambda-durable`）托管状态转移、重试与补偿，禁止在函数代码内通过多个 Lambda 同步链式调用或手写长等待/退避循环来做流程编排；反之，若仅为单步或无等待的简单 CRUD，应直接留在函数内执行，避免过度引入编排组件与成本。
- **理由**：函数间同步链式调用既制造紧耦合，又让上游函数在等待下游期间白白按墙钟时长双重计费，且容易触及网关超时或锁死重试逻辑；编排层将状态持久化、等待挂起（不耗计算费）与失败补偿外置，大幅降低应用代码复杂度。
- **出处**：`merged v2` §1 Design principles（L279）、Choosing an AWS serverless service（L667、L682、L838）、§3 REL04-BP02（L1258、L1267）、SL Reliability-Foundations（L1660、L1672）、SL Reliability-Failure management（L1683、L1689）；`lambda-dg-kb/02-design-playbook.md` §2.3（L70–71）、§4（L99–110）。
- **被取代的旧出处**：`merged v2` §1 Design principles（L279，2022 年 Serverless Lens 仅提出“用状态机 Step Functions 编排，不用函数编排”）——2026-11-27 Lambda Developer Guide 引入 `Lambda Durable Functions` 后，代码优先编排已与 `step-functions` 并列为合法编排候选（详见 `SEED-INTER-09`）。

### SEED-INTER-09
- **维度标签**：`交互方式`、`计算形态`
- **服务标签**：`lambda-durable`、`step-functions`、`Lambda Event Functions`
- **情境**：已确定需要多步/长流程编排（兑现 H4：Durable Functions 归入 B2 交互/编排层与 Step Functions 并列决策），需要在 `lambda-durable` 与 `step-functions` 之间二选一。
- **倾向**：当流程以**复杂代码逻辑为主**、希望直接复用单体已有业务语言（JS/TS、Python、Java、Go、Rust、C#）表达分支/循环/长等待/外部回调（`waitForCallback`）且无需跨账号 invoke 时，优先 `lambda-durable`；当流程以**多 AWS 服务原生集成**（220+ 服务免胶水直接调用）、可视化审计与跨服务治理，或超大规模 S3 数据并行（Distributed Map）为主时，优先 `step-functions`。
- **理由**：`lambda-durable` 通过 SDK 的 checkpoint/replay 机制支持最长 1 年异步执行（单操作 payload 上限 1 MB、单执行持久化数据上限 100 MB、单执行最多 30,000 次操作），`wait()`/`waitForCallback()` 挂起时不计计算费，但要求 replay 路径严格确定性（随机数、时钟、外部 API 与写操作等副作用必须封装在 `step()` 内）；`step-functions` 采用声明式 ASL 状态机，免去了大量调用其他 AWS 服务的胶水函数并提供原生可视化追踪。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L599、L682、L838、L840）；`lambda-dg-kb/02-design-playbook.md` §2.2（L62–63）、§4（L102–103）；`lambda-dg-kb/07-durable-functions.md` §1–2（L9–30）、§4（L46–48）、§7–9（L70–108，引 DG pp.2002–2043、pp.3627–3628）。
- **被取代的旧出处**：`merged v2` §1 Choosing an AWS serverless service（L599、L682，2026-09-04 记载 Durable Functions 每次单次 invoke 沿用旧 15 分钟上限）——已被 2026-11-27 Lambda Developer Guide（`lambda-dg-kb/07-durable-functions.md` §4 L46）更新为 Event Functions 单次 invoke 最长 **30 分钟**，整体 `ExecutionTimeout` 最长 **1 年**。

### SEED-INTER-10
- **维度标签**：`交互方式`
- **服务标签**：`step-functions`
- **情境**：已决定采用 `step-functions` 编排多步流程，需在 Standard Workflow、Asynchronous Express Workflow 与 Synchronous Express Workflow 之间选型。
- **倾向**：流程总时长可能超过 5 分钟（最长 1 年）、包含不可重复执行的非幂等动作（需要 exactly-once 语义）、需要完整可审计执行历史或人工回调等待 → 选 **Standard**；高吞吐（超过 Standard ~2K/s 启动率，最高支持 >100K/s）、单次严格 ≤5 分钟且全部步骤幂等 → 选 **Express**（调用方需同步等待编排结果用 **Sync Express**，否则用 **Async Express**）；混合场景可用 **Standard 嵌套调用 Express**，将高频短子流程卸载到 Express 降本。
- **理由**：Standard 按状态转换次数计费，在高吞吐短流程下成本远高于按执行次数+时长+内存计费的 Express；但 Express 最长仅 5 分钟（超限直接 `States.Timeout` 失败），且异步为 at-least-once、同步为 at-most-once 语义，不适合非幂等或需长等待的事务步骤。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L625–626、L815–817）、§3 SL Reliability-Failure management（L1695）、§8 SL Step Functions（L5341–5349）、SL Step Functions Express Workflows（L5457–5487）；`step-functions-dg-kb/08-best-practices-quotas-and-design.md` §1（L9–14）、§7（L61–62，引 DG p.1101、p.1114）。

### SEED-INTER-11
- **维度标签**：`交互方式`、`数据层`
- **服务标签**：`step-functions`、`S3`
- **情境**：使用 `step-functions` 编排包含较大中间数据（如文件/媒体元数据列表、批量结果）、长耗时外部任务（如 ECS Fargate 任务、外部审批）或长循环的工作流。
- **倾向**：① 状态间传递数据超过 **256 KB** 时，将大载荷写入 S3 并在状态间仅传 **S3 ARN**（Distributed Map 用 `ResultWriter` 写 S3）；② 等待外部任务完成时优先使用 `.sync` 服务集成或任务令牌回调（callback），禁止在状态机内用 `Wait` 循环高频轮询；③ 避免单次 Standard 执行无限循环触及 execution history 事件数上限，长循环应拆分为新 execution 续跑，且每个 Task 须配置显式 `TimeoutSeconds`（并确保下游 Lambda 超时小于外层 Task 超时）。
- **理由**：Step Functions 状态间载荷硬上限为 256 KB，超限即报错失败；Standard 按状态转换计费，轮询循环会成倍推高成本并耗尽单次 execution 的 history 配额；不配超时会导致工作流在外部故障时永久卡死。
- **出处**：`merged v2` §8 SL Step Functions（L5349）、SL Step Functions Express Workflows（L5459–5475）；`step-functions-dg-kb/08-best-practices-quotas-and-design.md` §1–4（L10–38，引 DG pp.1101–1109）。

### SEED-INTER-12
- **维度标签**：`交互方式`、`计算形态`、`被路由的方式`
- **服务标签**：`sqs`、`step-functions`、`eventbridge`、`API Gateway`、`Lambda Event Functions`
- **情境**：入口网关或上游组件仅需把请求/事件写入队列、启动工作流或转发至另一 AWS 服务，中间不包含自定义业务校验、复杂数据转换或定制响应 ID 生成逻辑。
- **倾向**：优先使用托管服务的**直连集成**（如 API Gateway Service Proxy 直连 SQS / Step Functions、Step Functions Optimized/SDK 集成直连 DynamoDB/S3/SQS、EventBridge Pipes 直连队列/流与目标），省去仅做“透传”的胶水 Lambda；仅当需要自定义业务逻辑、定制返回格式或复杂转换（且 VTL mapping template 维护测试成本过高）时，才保留 Lambda。
- **理由**：消除纯透传胶水 Lambda 可直接去掉一层函数调用费、冷启动延迟与代码维护面；但直连若需编写复杂 mapping template 会抬高调试与测试难度，须在“省一跳”与“可维护性”间权衡。
- **出处**：`merged v2` §3 Choosing an AWS application integration service（L1810）、§8 SL Step Functions（L5408、L5416）、§10 SL Direct integrations（L9330–9344）；`step-functions-dg-kb/08-best-practices-quotas-and-design.md` §5（L43）。

### SEED-INTER-13
- **维度标签**：`交互方式`、`计算形态`、`数据层`
- **服务标签**：`sqs`、`sns`、`eventbridge`、`s3-event`、`sync-sdk`、`Lambda Event Functions`
- **情境**：B2 为单位间边选定了异步事件/消息（`sqs`、`sns`、`eventbridge`、`s3-event` 或异步 `lambda:Invoke` `InvocationType=Event`）对接 Lambda Event Functions 消费者。
- **倾向**：必须将以下四项作为交互层配套底线纳入方案——① **写操作幂等**：消费端基于业务唯一键（UUID/KSUID 等，禁用时间戳）+ 去重状态表/条件写实现幂等；② **死信兜底**：所有异步 invoke、EventBridge 规则、SNS 订阅与 SQS 队列均须配置 DLQ 或 on-failure destination；③ **SQS ESM 语义对齐**：启用 `partial batch response`（`batchItemFailures`），并将队列 visibility timeout 设为至少 **6× function timeout + batching window**；④ **载荷红线**：异步 invoke 单事件不超过 **1 MB**（ESM 单批不超过 **6 MB**），超大载荷改为 S3 引用。
- **理由**：分布式异步投递与 ESM 均为 at-least-once 语义，网络重试与确认丢失导致的重复投递属于常态；未配 DLQ 会静默丢失失败任务；SQS visibility timeout 过短会让仍在处理中的消息提前重新可见引发重复处理；未开 partial batch response 会导致单条毒丸消息拖累整批反复重试。
- **出处**：`merged v2` §1 Design principles（L281）、§3 REL04-BP04（L1329–1346）、SL Reliability-Failure management（L1678–1689）、Choosing an AWS application integration service（L2215–2216）；`lambda-dg-kb/02-design-playbook.md` §3.1–3.2（L79–80、L93–95）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §3（L41–48）、§4.2（L67–72）、§7.2（L135–136）、§8（L207–217，引 DG pp.1156–1180、p.1914、p.1917、p.3624）。
- **被取代的旧出处**：`merged v2` §3 `Amazon SQS, Amazon SNS, or Amazon EventBridge?`（2025-11，L2288、L2324）称 SNS 对 Lambda 与 SQS 订阅者提供“exactly-once delivery”——与 `merged v2` §3 REL04-BP01（L1151、L1167）、REL04-BP04（L1329–1333）及 2026-11-27 Lambda Developer Guide（`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §4.2 L67、§8 L217）冲突；架构设计一律按 **at-least-once + 消费端幂等** 口径执行，不依赖上游宣称的 exactly-once。

### SEED-INTER-14
- **维度标签**：`交互方式`、`计算形态`、`被路由的方式`
- **服务标签**：`realtime-push`、`API Gateway WebSocket API`、`ALB`、`ECS Fargate / Express Mode`、`EC2`、`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：A1 分析检出单体对外暴露客户端实时推送契约（原生 WebSocket、Socket.IO 等自定义长连接协议，或 SSE 单向流）；若单体无实时推送接口，则不激活 `realtime-push`。
- **倾向**：严格遵守 H3（对外推送协议与客户端契约不变）分协议选型——
  1. **原生 WebSocket**：无状态事件驱动推送可选 `API Gateway WebSocket API` + `Lambda Event Functions`（连接 ID 外置存储）；需进程内连接状态、房间广播或已复用容器入口时选 `ALB → ECS Fargate / EC2`；
  2. **Socket.IO 等自定义协议/粘性长连接**：受 H3 约束**只能**选 `ALB → ECS Fargate / EC2`（排除 API Gateway WebSocket 与 Lambda）；
  3. **SSE（Server-Sent Events 单向流）**：可选 `ALB → ECS Fargate / EC2`，或采用支持流式响应的 `Lambda Web Functions` / `Lambda Event Functions`（响应流上限 200 MB，但须满足单连接时长不超过 Web Functions 900 秒上限）；
  4. **AWS AppSync**：默认不纳入常规枚举，仅当 A1 检出单体对外契约原本就是 GraphQL 时作为特例入口候选。
- **理由**：Lambda Event Functions 短生命周期无法直接持有客户端长连接，Lambda Web Functions 明确**不支持 WebSocket upgrade** 且为半双工请求路径；API Gateway WebSocket API 仅托管标准原生 WebSocket 帧，无法无改写兼容 Socket.IO 的握手/轮询降级协议；把 REST/Socket.IO 单体强迁至 AppSync GraphQL 会直接破坏对外契约（违反 H3）。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L599、L610、L612、L682、L740）、§8 SL Step Functions（L5410、L5430）、AWS Fargate or AWS Lambda?（L7355、L7403）；`lambda-dg-kb/09-web-functions.md` §5（L59–61，引 DG p.2729）；项目枚举与 H3 边界见 `hybrid-migration-pipeline-design.md` §1 H3、§4.2 B2（L563）。

### SEED-INTER-15
- **维度标签**：`交互方式`、`是否拆出`、`被路由的方式`
- **服务标签**：`sync-sdk`、`sync-http`、`sqs`、`eventbridge`、`EC2`、`Lambda Event Functions`
- **情境**：待拆出的重负载或异构计算能力位于单体内部调用链深处（无独立对外 URL 路径，无法由外部代理按路由拦截），或外层鉴权/会话上下文与单体深度耦合暂不拆离，但仍希望将该子能力独立部署扩缩。
- **倾向**：采用混合模式 ④（Branch by Abstraction），在留存单体内部引入抽象层直接调用外部新服务，并在依赖图边上标注 `origin=monolith`：需要同步结果时用 `sync-sdk`（如 `lambda:Invoke`）或 `sync-http`，后台可异步化任务优先用 `sqs` 或 `eventbridge`；避免将其用于需要跨留存单体与外部服务共享本地数据库强事务的路径。
- **理由**：Branch by Abstraction 可在不改造外部路由与客户端契约的前提下剥离内部热点或重依赖模块；但缺点是需要修改留存单体代码、留存单体仍处于入口主路径上（需随全部入口流量扩缩），且跨边界强一致事务难以保证。
- **出处**：`modernization-decomposing-monoliths.pdf`（PDF pp.17–19，正文 pp.14–16，转引自 `hybrid-migration-pipeline-design.md` Q6.3 L438–441、Q6.5 L475、§4.2 B2 L564）；`merged v2` §3 REL04-BP02（L1201–1203）。

### SEED-INTER-16
- **维度标签**：`交互方式`、`计算形态`
- **服务标签**：`sqs`、`sync-http`、`sync-sdk`、`Lambda Event Functions`
- **情境**：服务面临高突发流量，但其下游依赖（留存单体、关系型数据库、限流第三方 API）不具备与 Lambda 同等的秒级扩容能力；或者高优先级同步关键路径与低优先级后台异步消费者共享同一账号并发配额。
- **倾向**：在交互层与消费端联合施加背压与隔离——① 突发写流量/后台任务在入口后接入 `sqs` 缓冲，并通过 ESM 最大并发或函数 `reserved concurrency` 限流保护下游；② 同步接口过载时快速失败返回明确 `429`，由单一上游层执行带指数退避与抖动（exponential backoff with jitter）及最大尝试上限的受控重试；③ 为关键路径函数与后台异步任务做并发隔离，防止后台积压抢光账号并发池。
- **理由**：Lambda 极速按请求扩容（每 10 秒 1,000 环境）极易冲垮固定容量的下游并引发级联退化；同时同步、异步与流式调用在触发限流时的语义完全不同（同步返回 429、异步排队重试最长 6 小时、流式重试至记录过期），必须在 B2 交互选型阶段即对齐背压机制。
- **出处**：`merged v2` §3 REL05-BP03（L1472–1479、L1484）、REL05-BP04（L1518–1520）、SL Reliability-Foundations（L1623、L1631–1647）；`lambda-dg-kb/02-design-playbook.md` §7（L156、L159）。

---

## 三、O1-v0 联动与本地资料覆盖度评估

### 1. 与其他 O1-v0 维度的共现联动

| 共现 O1-v0 维度 | 共现条目数 | 涉及条目 | 联动关系说明 |
| --- | :---: | --- | --- |
| **`计算形态`** | 12 | INTER-01, 02, 03, 04, 06, 07, 08, 09, 12, 13, 14, 16 | 最强联动：异步消息/ESM 与 S3/Scheduler 事件直接指向 `Lambda Event Functions`；`realtime-push`（WebSocket / Socket.IO）反向约束计算形态落在 `ECS Fargate / EC2`；长任务编排与下游背压需在“拆异步/编排 + Lambda”与“常驻计算 + 同步”间联合决策。 |
| **`数据层`** | 4 | INTER-02, 06, 11, 13 | 关键依赖：禁止共享数据库传消息；S3 事件与大载荷（>256 KB Step Functions / >1 MB 异步 invoke）强依赖 S3 引用模式；消费端幂等需配套状态去重存储（主库表 / DynamoDB / ElastiCache）。 |
| **`被路由的方式`** | 4 | INTER-01, 12, 14, 15 | 与 B3 入口拓扑强耦合：同步调用超时受 API Gateway 29/30s 约束；直连集成（API Gateway → SQS/Step Functions）决定入口路由形态；Socket.IO/WebSocket 强制约束 B3 选 ALB；④ 单体触发对应“由单体调用”。 |
| **`拆分粒度`** | 2 | INTER-03, 08 | 单位内按同步与异步步骤再拆（路线 A）时，通常同步接口接入口、异步步骤经 `sqs` / `s3-event` 或编排层解耦。 |
| **`是否拆出`** | 1 | INTER-15 | 混合模式 ④（`origin=monolith`）在留存单体不拆出的前提下，由单体内部异步或同步触发外部已拆出单位。 |

### 2. B2 交互枚举在本地文档中的覆盖度与空白点

| 交互枚举 | 涉及条目数 | 依据充分度 | 依据充分的方面 | 依据薄弱点 / 后续补资料或实测需求 |
| --- | :---: | :---: | --- | --- |
| **`sync-http` / `sync-sdk`** | 4 | **充分** | 时间耦合、可用性乘积、网关 29/30s 超时、同步失败不自动重试、单层退避重试。 | `sync-http`（经 VPC 内 ALB/Service Connect）与 `sync-sdk`（`lambda:Invoke`）在同 VPC 内的实际延迟与成本对比，需实测验证。 |
| **`sqs` / `sns` / `eventbridge`** | 9 | **充分** | 拉/推模型、持久化与保留期、Standard vs FIFO、SNS→SQS 扇出与过滤、EventBridge 内容路由与无序/延迟权衡、ESM 批处理/visibility/DLQ。 | 本地文档仅定性指出“EventBridge 可能引入额外延迟”，缺少 SQS / SNS / EventBridge 在同 Region 下的端到端投递延迟分布与高扇出成本拐点数据。 |
| **`s3-event` / `scheduler`** | 3 | **较充分** | S3 对象触发模型与同桶递归防护；EventBridge Scheduler 定时/cron/rate/时区与防批任务重入。 | 大批量上传场景下 `s3-event → Lambda` 直连与 `s3-event → SQS → Lambda` 在并发抖动和重试成本上的实测差异待补。 |
| **`step-functions` / `lambda-durable`** | 5 | **充分** | 2026-11-27 新文档详尽给出 Durable Functions 机制、配额与 Step Functions 对比；Step Functions Standard vs Express、256 KB 载荷、`.sync`/callback、history 配额完整。 | `lambda-durable` 属于 2026-11 新特性，本地文档尚无 `lambda-durable` vs `Step Functions Standard/Express` 在中等步骤数（3–10 步）下的真实延迟开销与单位成本对比，须在基准应用中实测标定。 |
| **`realtime-push`** | 1 | **偏薄弱** | API Gateway WebSocket API 定位、Fargate/EC2 长连接支持、Web Functions 不支持 WebSocket upgrade 且默认支持响应流。 | ① 本地文档**未系统收录 Socket.IO 粘性会话与 ALB 集成细节**（当前结论由 H3 + 协议约束推出）；② **SSE 走流式 Lambda（Event/Web Functions）** 在长连接维持成本、900s 重连体验与 ALB→Fargate 间的实测拐点为空白；③ API Gateway WebSocket API 配额（空闲超时/连接时长/消息体上限）未在本地 `merged v2` 中展开（可后续查阅 `apigateway-dg-kb/` 补充）。 |
| **④ 单体内部触发（`origin=monolith`）** | 1 | **中等** | `modernization-decomposing-monoliths.pdf` 清晰界定了 Branch by Abstraction 的适用条件与“改单体/不跨强事务/单体仍在主路径”代价。 | 留存单体高并发调用 `sync-sdk` vs `sqs` 对单体 CPU/连接池的回压影响需实测观察。 |

---

## 四、本次整合解决的来源冲突汇总

1. **多步流程编排候选范围（`SEED-INTER-08`、`SEED-INTER-09`）**
   - **采用（新）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/07-durable-functions.md` §1、§7，`02-design-playbook.md` §2.2、§4）——推出 `Lambda Durable Functions`，将编排模式扩展为“代码优先选 `lambda-durable`，多服务原生集成/可视化选 `step-functions`”。
   - **被取代（旧）**：2022 年 `Serverless Applications Lens`（`merged v2` §1 L279）——仅给出“用状态机（Step Functions）编排，不用函数编排”的单一建议。
2. **Lambda Durable Functions 单次 invoke 超时上限（`SEED-INTER-09`）**
   - **采用（新）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/07-durable-functions.md` §4 L46）——Event Functions 单次 invoke 上限已提升至 **30 分钟（1,800 秒）**，整体 durable `ExecutionTimeout` 最长 **1 年**（与 `seed-pilot-compute.md` `SEED-COMP-08` 一致）。
   - **被取代（旧）**：2026-09-04 `Choosing an AWS serverless service`（`merged v2` §1 L599、L682）——仍记载 Durable Functions 每次单次调用受旧 **15 分钟** 上限约束。
3. **SNS 对 Lambda / SQS 的投递语义与消费端幂等要求（`SEED-INTER-13`）**
   - **采用（新/更严谨）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §4.2 L67、§8 L217）与 `merged v2` §3 REL04-BP01（L1151、L1167）、REL04-BP04（L1329–1333）——明确所有异步投递与 ESM 消费在网络重试或确认丢失下均可能出现重复，**所有写操作消费者必须设计幂等**。
   - **被取代（旧/易误导）**：2025-11 `Amazon SQS, Amazon SNS, or Amazon EventBridge?`（`merged v2` §3 L2288、L2324）——表格与正文笼统宣称 SNS 对 Lambda 与 SQS 订阅者提供 “exactly-once delivery”，若直接采信会导致消费端省略幂等保护而引发重复副作用。
