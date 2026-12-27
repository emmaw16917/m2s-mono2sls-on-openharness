# 架构设计先验种子试点：计算形态（Compute Form）

> **状态**：试点草案（2026-12-05，对应 `hybrid-migration-pipeline-design.md` Q4.5 / Q4.6）
> **范围**：仅覆盖 **计算形态** 决策维度，候选集严格限定为 **H4**：
> `Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`。
> **已排除**：H4 剔除项（Lambda MicroVMs、Lambda Managed Instances、EKS、Batch、App Runner、Lightsail、Elastic Beanstalk；Lambda Durable Functions 归交互/编排，不作计算候选）、H1（多 Region/边缘/Local Zones）、H7（多 AZ 高可用）、H8（Savings Plans / RI / Spot），以及非设计先验的流程/组织指导与 D 阶段细粒度调优参数。
> **冲突处理原则**：来源冲突以最新文档为准（2026-11-27 Lambda Developer Guide > 2026-11-13 Compute Decision Guide > 2026-08/09 Decision Guides > 2022 Serverless Lens）；被取代的旧建议仅记入 `被取代的旧出处` 备查。
> **资料简称**：`merged v2` 指 `aws architecture reference (merged v2).md`；`lambda-dg-kb/...` 指同目录 `lambda-dg-kb/` 下对应文件。

---

## 一、种子条目总览（共 21 条）

| ID | 核心判断（简述） | 关联 H4 候选 | 共现维度 |
| --- | --- | --- | --- |
| SEED-COMP-01 | 按组件特征混用多种计算形态，不强行全应用统一 | 全部 4 种 | — |
| SEED-COMP-02 | 突发、间歇、可归零流量 → 优先 Lambda | Event / Web / Fargate / EC2 | — |
| SEED-COMP-03 | 持续稳态、高吞吐可预测流量 → 倾向 Fargate / EC2 | Fargate / EC2 / Event / Web | — |
| SEED-COMP-04 | 队列/流/对象存储/定时触发的离散异步任务 → 优先 Event Functions | Event / Web / Fargate | 交互方式 |
| SEED-COMP-05 | 标准 Node.js HTTP Web 框架且 I/O 密集 → 优先 Web Functions | Web / Event | 拆分粒度、被路由的方式 |
| SEED-COMP-06 | CPU 密集同步计算或超 2 vCPU/2 GB、10s 启动、512 MB 包体的 HTTP 服务 → 排除 Web Functions | Web / Fargate / EC2 / Event | — |
| SEED-COMP-07 | 非 Node.js 生产运行时或自定义运行时/重 OS 依赖的 HTTP 服务 → 倾向 Fargate / EC2 | Fargate / EC2 / Web / Event | — |
| SEED-COMP-08 | 单次连续计算超 Lambda 超时上限（30 分钟 / 900 秒）→ 倾向 Fargate / EC2 | Fargate / EC2 / Event / Web | 交互方式、拆分粒度 |
| SEED-COMP-09 | 持久双向连接（WebSocket）、全双工流或非 HTTP 协议 → 倾向 Fargate / EC2 | Fargate / EC2 / Web / Event | 交互方式、被路由的方式 |
| SEED-COMP-10 | H3 下同步端点直传大载荷（超 6 MB / 10 MB）→ 避开 Event Functions 同步调用 | Fargate / EC2 / Web / Event | 被路由的方式 |
| SEED-COMP-11 | 需 CPU/内存独立配比或单任务超 10 GB / 6 vCPU → 选 Fargate 或 EC2 | Fargate / EC2 / Event / Web | — |
| SEED-COMP-12 | 需 GPU/专用加速器、高本地 I/O 或超大网络带宽 → 选 EC2 | EC2 / Fargate / Event / Web | — |
| SEED-COMP-13 | 需维护进程内/本地状态或完整 OS 控制 → 倾向 EC2 或 Fargate | EC2 / Fargate / Event / Web | 是否拆出、数据层 |
| SEED-COMP-14 | 尾延迟极敏感（如亚 100ms p99）且冷启动重的运行时 → 倾向 Fargate / EC2 常驻温热 | Fargate / EC2 / Event / Web | — |
| SEED-COMP-15 | 高并发访问关系型数据库（RDS / Aurora）→ 选 Lambda 须权衡连接池代理与 ENI 约束 | Event / Web / Fargate / EC2 | 数据层 |
| SEED-COMP-16 | 需纯 VPC 私有入站、PrivateLink 或精细网络控制 → 选 Fargate / EC2，排除 Web Functions | Fargate / EC2 / Web / Event | 被路由的方式、待新增维度: 网络边界 |
| SEED-COMP-17 | 选 Event Functions 时避免把单体塞进单个“肥函数” → 应按职责拆细 | Event / Web / Fargate | 拆分粒度 |
| SEED-COMP-18 | 容器化 Web/API：标准快速托管选 ECS Express Mode，定制网络/部署策略选标准 ECS Fargate | Fargate | 被路由的方式 |
| SEED-COMP-19 | 已容器化且在 Fargate 规格内、无需底层主机控制 → 优先 Fargate 而非自管 EC2 | Fargate / EC2 | 是否拆出 |
| SEED-COMP-20 | 面对高突发流量但下游吞吐受限 → 选 Lambda 须配合队列削峰或并发上限，否则转固定容量层 | Event / Web / Fargate / EC2 | 交互方式 |
| SEED-COMP-21 | 同运行时/同主库的多个常驻 Fargate 单位可评估共享 `service_group`（轻量 worker 作 sidecar）以摊薄固定地板，但需排除异构配比/重依赖/独立扩缩场景 | Fargate | 拆分粒度、是否拆出 |

---

## 二、计算形态先验种子条目

### SEED-COMP-01
- **维度标签**：`计算形态`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：单体拆分后，不同组件在流量形态、执行时长、状态持有或运行时依赖上差异显著（例如同步 HTTP API、异步文件/事件处理、长耗时批处理共存）。
- **倾向**：按组件分别选择最匹配的计算形态，在同一应用中组合多种形态，而非为了管理单一而把所有组件强行塞入同一种计算服务。
- **理由**：不同计算形态在控制权、弹性、计费模式与运行时限额上各有取舍；全应用统一形态会导致部分组件过度预置或被迫绕过硬限制。不过混用形态会增加一定的运维面，需要与收益权衡。
- **出处**：`merged v2` §8 PERF02-BP01（L4979、L5000、L5005、L5022）、Choosing an AWS compute service（L5517、L5594–5597）、AWS Fargate or AWS Lambda?（L7344）；`lambda-dg-kb/02-design-playbook.md` §1（L40）。

### SEED-COMP-02
- **维度标签**：`计算形态`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：组件流量不可预测、峰均比高、存在长时间空窗或极低请求量（需要空闲缩容至零），且单次执行满足 Lambda 的运行时与限额要求。
- **倾向**：优先 `Lambda Event Functions` 或 `Lambda Web Functions`，而非 `ECS Fargate / Express Mode` 或 `EC2`。
- **理由**：Lambda 按实际调用与消耗计费、空闲无费用，且能按请求从零快速扩容（Event Functions 扩容速率达每 10 秒 1,000 个执行环境）；Fargate 与 EC2 均按已分配容量/运行时长持续计费，空闲期仍产生固定开销，且静态或慢速扩容在尖峰下易出现过度预置或响应退化。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L676、L691、L699、L721）、§8 PERF02-BP01（L5018）、Choosing an AWS compute service（L5697）、AWS Fargate or AWS Lambda?（L7427、L7478–7480、L7486）；`lambda-dg-kb/09-web-functions.md` §1（L12）、§7（L87）。

### SEED-COMP-03
- **维度标签**：`计算形态`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：组件长期处于持续、可预测的高吞吐稳态负载，流量很少回落到低谷或零。
- **倾向**：倾向 `ECS Fargate / Express Mode` 或 `EC2`，而非 `Lambda Event Functions` / `Lambda Web Functions`。
- **理由**：Lambda 费用随请求量和执行时长线性增长；在持续高吞吐下，按已分配资源/实例时长计费的 Fargate（按秒计费、最低 1 分钟）或 EC2（按小时/秒计费）在已预置容量内成本相对平稳，通常更具成本优势。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L693、L699）、§8 PERF02-BP01（L5018）、AWS Fargate or AWS Lambda?（L7476、L7486）。

### SEED-COMP-04
- **维度标签**：`计算形态`、`交互方式`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`
- **情境**：组件由 S3 对象事件、SQS 队列、SNS 主题、EventBridge、DynamoDB Streams / Kinesis 流或定时调度触发，执行离散事件或后台异步任务。
- **倾向**：优先 `Lambda Event Functions`；不要选择 `Lambda Web Functions`，一般也无需选 `ECS Fargate / Express Mode`（除非触及超时或资源硬限）。
- **理由**：Event Functions 原生集成 200+ AWS 事件源与事件源映射（ESM），自动处理拉取、批量触发与按量伸缩；Web Functions 仅面向 HTTP 请求，明确不用于队列/文件事件处理；Fargate 非原生事件驱动，对接 SQS/Kinesis 需自行编写轮询与消费样板代码。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L599、L676、L678、L736）、§8 Choosing an AWS compute service（L5582、L5843）、AWS Fargate or AWS Lambda?（L7396、L7398）；`lambda-dg-kb/02-design-playbook.md` §2.2（L58–59）；`lambda-dg-kb/09-web-functions.md` §2（L19）。

### SEED-COMP-05
- **维度标签**：`计算形态`、`拆分粒度`、`被路由的方式`
- **服务标签**：`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：组件是基于标准 Node.js HTTP Web 框架（如 Express、Hono、Fastify、Next.js）的同步 REST/GraphQL API、微服务或 SSR Web 应用，且请求主要时间花在等待数据库或下游 API 等 I/O 上，希望不改写框架、无适配器迁移并利用单环境多并发。
- **倾向**：优先 `Lambda Web Functions`，而非将框架硬塞进 `Lambda Event Functions` 或强行拆成大量细粒度 Event Functions + API Gateway。
- **理由**：Web Functions 采用标准端口监听 HTTP Server 模型，无需 Lambda 适配器；单个执行环境可并发处理多个请求（默认 64，上限 128），突发流量可复用温热环境；其计费为“请求 + 活跃 CPU 时间 + 环境生命周期内存”，等待 I/O 期间几乎不消耗活跃 CPU，比按总墙钟时长计费的 Event Functions 更适合 I/O 密集型 Web 后端。
- **出处**：`merged v2` §8 Choosing an AWS compute service（L5583–5585、L5674–5675、L5755、L5844）；`lambda-dg-kb/02-design-playbook.md` §2.2–2.3（L59、L67）、§8（L168）；`lambda-dg-kb/09-web-functions.md` §1–2（L9–14、L18–20）。
- **被取代的旧出处**：`merged v2` §8 Serverless Applications Lens - Performance efficiency - AWS Lambda（L5276，2022 年建议“使用 API Gateway 原生路由而非在 Lambda 中运行 Web 框架路由”——已被 2026 年原生支持 Web 框架的 Lambda Web Functions 取代；仅在仍选用 Event Functions 时保持轻量化原则有效）。

### SEED-COMP-06
- **维度标签**：`计算形态`
- **服务标签**：`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`
- **情境**：HTTP 服务虽然使用 Node.js，但包含 CPU 密集型同步计算、单环境内存需求超过 2 GB、服务启动监听时间超过 10 秒，或部署包解压超 512 MB / `/tmp` 临时空间超 512 MB。
- **倾向**：排除 `Lambda Web Functions`，转向 `ECS Fargate / Express Mode` 或 `EC2`（若为短时独立计算且可接受单并发处理器模型，也可评估最高支持 10 GB / 6 vCPU 的 `Lambda Event Functions`）。
- **理由**：Web Functions 每执行环境固定为 2 vCPU / 2 GB 不可调大，初始化超时严格为 10 秒，部署包解压上限 512 MB、`/tmp` 上限 512 MB；且 Node.js 为单线程事件循环，CPU 密集同步操作会阻塞同一执行环境内并发共享的其他请求。
- **出处**：`lambda-dg-kb/09-web-functions.md` §8（L92、L95）、§10（L113–122）。

### SEED-COMP-07
- **维度标签**：`计算形态`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：同步 HTTP 服务或微服务使用 Java、Go、.NET、Ruby、PHP、Rust 或生产级 Python Web 框架，或依赖复杂 OS 级二进制与自定义运行时，且不希望改写为事件处理器模型。
- **倾向**：优先 `ECS Fargate / Express Mode`；若还需完整 OS/内核定制则选 `EC2`；排除 `Lambda Web Functions`。
- **理由**：Web Functions 生产环境仅支持 Node.js（`nodejs24.x`/`nodejs26.x`，Arm64；`python3.15` 仍处于 Preview，不建议用于生产）；Event Functions 虽支持多语言与自定义运行时/容器镜像，但要求事件处理器模型且单环境单并发；Fargate 支持任意可打包为 Docker 容器的语言与运行时，ECS Express Mode 可从容器镜像直接拉起托管 Web 服务。
- **出处**：`merged v2` §8 Choosing an AWS compute service（L5567、L5588、L5844、L5846）、Choosing an AWS container service（L6781、L6835）、AWS Fargate or AWS Lambda?（L7353、L7380–7391）；`lambda-dg-kb/09-web-functions.md` §9（L100–104）。

### SEED-COMP-08
- **维度标签**：`计算形态`、`交互方式`、`拆分粒度`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：单次连续计算任务超过 `Lambda Event Functions` 的 30 分钟（1,800 秒）超时上限，或同步 HTTP 请求超过 `Lambda Web Functions` 的 900 秒（15 分钟）上限（如视频转码、大批量 ML 批处理），且无法自然拆分为短步骤。
- **倾向**：放在 `ECS Fargate / Express Mode` 或 `EC2` 上运行；仅当长流程主要由等待（外部回调、定时等）而非连续计算构成且可拆为离散短步骤时，才在交互/编排层使用 Step Functions 或 Durable Functions + Event Functions。
- **理由**：Fargate 与 EC2 对单次执行时长无硬上限，适合持续计算；Lambda 函数一旦偶发超限即不可预测地失败；等待型编排的优势仅在于等待期间不计费，连续计算负载仍以 Fargate/EC2 为宜。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L682、L684、L836、L838–840）、§8 AWS Fargate or AWS Lambda?（L7358、L7403、L7409）；`lambda-dg-kb/02-design-playbook.md` §2.1（L47）；`lambda-dg-kb/09-web-functions.md` §10（L114）；`lambda-dg-kb/01-overview-and-compute-primitives.md`（L26、L109，引 DG p.1042、p.3623）。
- **被取代的旧出处**：`merged v2` §1 Choosing an AWS serverless service（L599、L674、L682、L684、L836，2026-09-04）与 §8 AWS Fargate or AWS Lambda?（L7337、L7358、L7405，2026-08-21）中记录的 Event Functions 单次 15 分钟上限——已被 2026-11-27 Lambda Developer Guide（1,800 秒 / 30 分钟）取代。

### SEED-COMP-09
- **维度标签**：`计算形态`、`交互方式`、`被路由的方式`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：组件需要在计算层维持持久网络长连接（如原生 WebSocket 服务）、全双工 HTTP 流，或监听非 HTTP/1.1 的自定义 TCP/UDP 协议与端口。
- **倾向**：选择 `ECS Fargate / Express Mode` 或 `EC2`；排除 `Lambda Web Functions`（若仅为无状态事件驱动的 WebSocket 推送，可在入口/交互层评估 API Gateway WebSocket API + Event Functions，而非由计算层直接持连接）。
- **理由**：Web Functions 仅接受 HTTP/1.1、请求路径为半双工（须先完整转发请求体再写响应），且明确不支持 WebSocket upgrade；Event Functions 为无状态短时调用，不能持有持久连接；Fargate 与 EC2 运行常驻进程，支持持久连接以及 ALB/NLB 承载的 HTTP/HTTPS/WebSocket/TCP/UDP 流量。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L612、L682）、§8 AWS Fargate or AWS Lambda?（L7355、L7403、L7409）、Lightsail/Elastic Beanstalk/EC2（L7644）；`lambda-dg-kb/09-web-functions.md` §5（L54、L59–60）。

### SEED-COMP-10
- **维度标签**：`计算形态`、`被路由的方式`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：在保持对外 API 契约不变（H3，不能改为预签名 URL 直传 S3）的前提下，同步端点需要直接接收或返回大载荷（如大文件上传/下载），超出 6 MB 同步调用载荷上限（或 API Gateway 10 MB 请求上限）。
- **倾向**：避开 `Lambda Event Functions` 同步调用（响应虽可用流式响应突破 6 MB，但同步请求体仍受 6 MB 限制），优先留在 `ECS Fargate / Express Mode` 或 `EC2`；若满足运行时与规格约束，可评估 `Lambda Web Functions`（支持请求体流式转发与默认响应流式传输，但仍受半双工与 900 秒超时约束）。
- **理由**：Event Functions 同步调用请求/响应载荷硬上限为 6 MB（ESM 批量载荷上限亦为 6 MB）；在 H3 禁止修改上传协议的情况下，大请求体必须由无 6 MB 硬限或支持流式转发的计算与入口路径承接。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L599）、附录 A4（L12157、L12196）；`lambda-dg-kb/02-design-playbook.md` §3.1–3.2（L80、L86）；`lambda-dg-kb/09-web-functions.md` §5（L58、L60–61）。

### SEED-COMP-11
- **维度标签**：`计算形态`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：组件需要非对称的 CPU 与内存配比（如内存密集但低 CPU，或高 CPU 计算），或单任务资源超出 10 GiB 内存 / 6 vCPU（或部署包超出 250 MB 解压 / 10 GB 容器镜像）。
- **倾向**：优先 `ECS Fargate / Express Mode`（Linux 单任务支持 0.25–32 vCPU 与 0.5–244 GiB 独立配置，临时存储最高 200 GiB）；若单节点需求进一步超过 32 vCPU / 244 GiB，则选择 `EC2`。
- **理由**：Event Functions 的 CPU 严格按内存比例分配（128 MB–10 GB，最高 6 vCPU），无法独立调优配比；Web Functions 固定为 2 vCPU / 2 GB；Fargate 允许 CPU 与内存独立选型，而 EC2 可纵向扩展至最多 448 vCPU 与 24 TiB 内存。
- **出处**：`merged v2` §8 AWS Fargate or AWS Lambda?（L7359–7360、L7370、L7450–7456）、Choosing an AWS container service（L6886、L6890）、Lightsail/Elastic Beanstalk/EC2（L7579、L7614）。

### SEED-COMP-12
- **维度标签**：`计算形态`
- **服务标签**：`EC2`、`ECS Fargate / Express Mode`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：组件包含需 GPU 或专用加速器的并行计算（如 ML 推理/训练、媒体转码/渲染），或强依赖高 IOPS 块存储、极高网络带宽、或仅在 x86 架构验证过的指令集/软件。
- **倾向**：选择 `EC2`（匹配对应的加速计算、计算优化、内存优化、存储优化或网络优化实例族）。
- **理由**：在 H4 候选集中，AWS Fargate 明确不支持 GPU，Lambda Event Functions 与 Web Functions 亦不提供 GPU、底层块存储卷或硬件级定制；EC2 提供 400+–750+ 实例类型（含 GPU/Trainium/Inferentia、最高 64 TB / 64,000 IOPS 的独立 EBS 卷以及高带宽网络优化实例），能精准匹配硬件瓶颈。
- **出处**：`merged v2` §7 COST06-BP02（L4380、L4384）、§8 PERF02-BP05（L5179、L5198）、Choosing an AWS compute service（L5541–5542、L5652–5654、L5665–5667、L5722）、Choosing an AWS container service（L6889）、Lightsail/Elastic Beanstalk/EC2（L7579–7580、L7614）。

### SEED-COMP-13
- **维度标签**：`计算形态`、`是否拆出`、`数据层`
- **服务标签**：`EC2`、`ECS Fargate / Express Mode`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：组件需要保留进程内跨请求状态、本地持久状态或完整 OS/内核配置控制，属于难以立即无状态化的单体核心模块。
- **倾向**：需要完整 OS 控制与定制软件栈时留在/选用 `EC2`；若可容器化且仅需运行期进程内状态（关键数据仍外置持久化）则可选 `ECS Fargate / Express Mode`；避免强行迁入 `Lambda`。
- **理由**：Lambda 执行环境短生命周期且按设计无状态（内存与 `/tmp` 跨调用不保证保留，且禁止存放敏感用户状态），不提供 OS 级控制；Fargate 容器在运行期间可维持内存状态，EC2 则提供对操作系统、文件系统与运行时的完全控制。
- **出处**：`merged v2` §1 Serverless Lens Design principles（L277）、§8 PERF02-BP01（L5016、L5022）、Choosing an AWS compute service（L5676、L5818）、AWS Fargate or AWS Lambda?（L7362、L7411）、Lightsail/Elastic Beanstalk/EC2（L7684、L7696）、附录 A4（L12109）；`lambda-dg-kb/02-design-playbook.md` §5.2（L137–138）。

### SEED-COMP-14
- **维度标签**：`计算形态`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：同步 API 对尾延迟（如亚 100ms p99）高度敏感，且运行时初始化较重（如 Java/.NET 或大依赖包），无法容忍突发扩容带来的冷启动延迟波动。
- **倾向**：优先考虑常驻温热的 `ECS Fargate / Express Mode` 或 `EC2`；若仍选 `Lambda Event Functions`，必须将 SnapStart（仅支持 Java/Python/.NET）或付费的 Provisioned Concurrency 纳入方案与成本权衡（注意 `Lambda Web Functions` 无最小/预留环境配置）。
- **理由**：Lambda 按请求扩容会触发冷启动（从 <100ms 到 >1s 不等，受运行时、包体和初始化逻辑影响）；Fargate 任务与 EC2 实例启动后保持常驻温热，持续以稳定延迟响应请求，不产生逐请求冷启动。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L723、L725、L729）、§8 Serverless Lens AWS Lambda（L5243、L5296）、AWS Fargate or AWS Lambda?（L7435–7445）；`lambda-dg-kb/09-web-functions.md` §7（L87）。

### SEED-COMP-15
- **维度标签**：`计算形态`、`数据层`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：组件需高并发通过 SQL 访问 VPC 内的关系型数据库（按 H5 方案 A 为 Aurora / RDS）。
- **倾向**：若选 `Lambda Event Functions`，须配套评估 Amazon RDS Proxy（引入固定小时成本）和/或 reserved concurrency 保护数据库，并核算 VPC ENI 消耗；若不愿承担代理层固定成本或数据库连接是核心瓶颈，常驻多并发的 `ECS Fargate / Express Mode`、`EC2` 或单环境多并发的 `Lambda Web Functions` 在连接池复用上更有优势。
- **理由**：Event Functions 每个并发请求对应独立执行环境，各自建立数据库连接，高并发下极易耗尽关系型数据库连接上限，且 VPC 访问需占用 Hyperplane 共享 ENI（每 Region 默认 250 ENI 软上限）；常驻进程与多并发环境可在进程内复用连接池。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5282、L5284）、Code optimization（L5313）、AWS Fargate or AWS Lambda?（L7467、L7471）、附录 A4（L12168）；`lambda-dg-kb/02-design-playbook.md` §5.2（L140）。

### SEED-COMP-16
- **维度标签**：`计算形态`、`被路由的方式`、`待新增维度: 网络边界与入站安全`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`、`Lambda Web Functions`、`Lambda Event Functions`
- **情境**：组件需要部署在客户 VPC 内部接受纯私有入站访问、独立私有 IP、PrivateLink 私有连接、VPC Lattice 或自定义路由表/NACL 等精细网络控制。
- **倾向**：选择 `ECS Fargate / Express Mode` 或 `EC2`；排除 `Lambda Web Functions`。
- **理由**：Fargate 每个任务在客户 VPC 内拥有独立 ENI 与私有 IP，支持安全组、NACL、ELB、PrivateLink 与 VPC Lattice；EC2 拥有完整 VPC 网络控制；而 Lambda Web Functions 的入站端点公网可达且明确不支持 PrivateLink 或放入 VPC 内做入站（仅出站可通过 egress network connector 访问 VPC），Event Functions 默认运行在托管网络中（接入 VPC 资源需附着 VPC，私有入站需经 API Gateway 私有集成或内部调用）。
- **出处**：`merged v2` §8 AWS Fargate or AWS Lambda?（L7361、L7461–7466）、Lightsail/Elastic Beanstalk/EC2（L7684）；`lambda-dg-kb/09-web-functions.md` §6（L67–68、L73–77）。

### SEED-COMP-17
- **维度标签**：`计算形态`、`拆分粒度`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`
- **情境**：将单体业务迁往 `Lambda Event Functions` 时，面临“整包打成单个大函数”还是“按职责/路径拆成多个小函数”的抉择。
- **倾向**：若坚持使用 `Lambda Event Functions`，倾向拆分为单一职责的细粒度函数并移除每条路径未使用的依赖；若业务代码高度耦合、希望整体迁出，应改选 `Lambda Web Functions` 或 `ECS Fargate / Express Mode`。
- **理由**：单体式 Event Function 会把全部执行路径的依赖打包在一起，增大部署包体并显著拖慢冷启动与初始化；Event Functions 的核心设计原则是短小、简单、单一职责（Speedy, simple, singular）。
- **出处**：`merged v2` §1 Serverless Lens Design principles（L275）、§8 Serverless Lens AWS Lambda（L5261、L5274）、AWS Fargate or AWS Lambda?（L7438）。

### SEED-COMP-18
- **维度标签**：`计算形态`、`被路由的方式`
- **服务标签**：`ECS Fargate / Express Mode`
- **情境**：组件已决定以容器镜像方式在 Fargate 上运行 HTTP Web 应用或 API，需在 `Amazon ECS Express Mode` 与标准 `Amazon ECS on AWS Fargate` 之间选择。
- **倾向**：若只需标准 HTTPS 入口、ALB、自动扩缩与监控且不需定制底层网络/安全配置，优先 `ECS Express Mode`；若需要精细控制 VPC 网络、安全组、多容器任务编排或自定义蓝绿/金丝雀部署策略，则选标准 `ECS on Fargate`。
- **理由**：ECS Express Mode 不收额外服务费（仅按创建的 Fargate、ALB 等底层资源计费），从容器镜像一步拉起托管 Web 服务，显著降低部署复杂度；标准 ECS on Fargate 则在保持无服务器计算的同时保留完整的网络、安全与部署控制权。
- **出处**：`merged v2` §8 Choosing an AWS compute service（L5567、L5846）、Choosing an AWS container service（L6781、L6829、L6835–6836、L6842、L6869）、Lightsail/Elastic Beanstalk/EC2（L7629）。

### SEED-COMP-19
- **维度标签**：`计算形态`、`是否拆出`
- **服务标签**：`ECS Fargate / Express Mode`、`EC2`
- **情境**：组件已容器化（或希望以标准 Docker 镜像保持跨环境可移植性），资源需求在 32 vCPU / 244 GiB 以内且无需 GPU 或底层主机 OS 定制。
- **倾向**：优先 `ECS Fargate / Express Mode`，而非在 `EC2` 上自管容器或裸跑 EC2。
- **理由**：Fargate 移除底层 EC2 实例的供应、打补丁、容量规划与集群运维开销，同时提供任务级隔离（每任务独立运行环境与 IAM 角色）及容器可移植性；只有在需要超越 Fargate 规格上限、使用 GPU/特定实例族或完全掌控宿主机 OS 时，EC2 的运维负担才合理。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L710、L751）、§8 Choosing an AWS compute service（L5704）、Choosing an AWS container service（L6803、L6884–6892）、AWS Fargate or AWS Lambda?（L7324、L7334）。

### SEED-COMP-20
- **维度标签**：`计算形态`、`交互方式`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：组件面临高突发流量，但其调用的下游依赖（如单实例数据库、遗留单体、外部限流 API）吞吐受限、无法同步弹性扩容。
- **倾向**：若选 `Lambda Event Functions`，不能仅靠其自动按请求高速扩容，必须配合 `交互方式`（如 SQS 队列削峰）或并发上限（reserved concurrency）保护下游；若选 `Lambda Web Functions`，须配置 `maxEnvironments` / `rateLimit` 并处理 429/503；若工作负载本就适合按固定并发背压稳态处理，也可留在 `ECS Fargate / Express Mode` 或 `EC2`。
- **理由**：Lambda 极快的按请求扩容能力（Event Functions 每 10 秒 1,000 环境，Web Functions 最高 100,000 RPS/Region）容易在突发时冲垮不具备同等弹性的下游，导致级联失败。
- **出处**：`merged v2` §8 PERF02-BP04（L5158）、附录 A4（L12153、L12168）；`lambda-dg-kb/02-design-playbook.md` §7（L156、L159）；`lambda-dg-kb/09-web-functions.md` §7（L82–86、L88）。

### SEED-COMP-21
- **维度标签**：`计算形态`、`拆分粒度`、`是否拆出`
- **服务标签**：`ECS Fargate / Express Mode`
- **情境**：B1 已按业务域划出多个候选单位，B2 为其中多个单位选择 `ECS Fargate / Express Mode`；这些单位共享相同运行时、同一托管主库，且缺乏重型原生二进制依赖、显著异构 CPU/内存配比或独立的故障/扩缩隔离需求（典型为中低流量或强成本地板约束的单体迁移，含轻量后台 worker）。
- **倾向**：倾向通过 `service_group`（如 `core-api`）将这些同运行时、同主库的 Fargate 单位凝聚进 1–2 个共享容器服务组部署（轻量后台 worker 可作为同任务 sidecar 或同镜像子进程），在保留代码模块边界的前提下摊薄常驻任务地板 `F_n`；**反例/不适用边界**：若某单位存在重原生二进制/大包体拖累其他路由、需非对称 CPU/内存配比、承担持续高稳态独立扩缩热点，或有强故障/安全边界隔离需求，则应保持独立 `service_group` 单独部署。
- **理由**：每个独立 ECS Fargate 服务至少需要常驻 1 份最小任务容量（如 1 vCPU / 2 GiB）；若将原本耦合在同一运行时与主库的小型应用拆成 N 个独立常驻 Fargate 服务，固定成本地板会按 N 倍线性放大（易直接超过单体 `F_m` 而丧失低中负载经济性），且额外引入跨服务网络跳转开销。共享服务组将业务模块化与部署常驻地板解耦，后续仍可在实测暴露热点或隔离需求时再将瓶颈子域拆出。
- **出处**：`pipeline-design` O6 实测演化提案（2026-12，Linkding-PG 过度拆分 `F_n=$0.6435/h > F_m=$0.3663/h` 诊断）；关联 `SEED-DECOMP-01`（避免分布式单体与过度拆细）、`SEED-COMP-03` / `SEED-COMP-19`。

---

## 三、O1-v0 检验报告（对应 Q4.6）

### 1. 有没有放不进任何 O1-v0 维度的条目（可能漏了什么维度）？
- **20 条条目均能落入 `计算形态` 主维度**，没有完全放不进 O1-v0 的孤立条目。
- **但暴露出 1 个潜在遗漏维度（或需明确归属）**：
  - **网络边界与入站安全**（见 `SEED-COMP-16`）：`Lambda Web Functions` 仅提供公网可达 HTTPS 端点、不支持 PrivateLink/VPC 入站，且其鉴权模型（`IamAuth` vs `ApplicationManaged`）与 VPC 内私有服务（Fargate/EC2）截然不同。O1-v0 目前只有 `被路由的方式`（API Gateway / ALB / 单体调用），尚未显式刻画“组件是否必须纯 VPC 私有入站”以及“认证承载层”（这也印证了 Q4.6 L340 的猜测）。建议后续决定：是将其并入工作负载级入口拓扑（I1/Q6）作为全局约束，还是作为每单位的轻量属性。
- **另发现 1 处 B 阶段与 D 阶段的边界模糊**：
  - `SEED-COMP-14`（冷启动缓解：SnapStart / Provisioned Concurrency）和 `SEED-COMP-15`（RDS Proxy）在 Q4.6 中被划归 D 阶段调优或配套组件，但它们会直接改变 B 阶段的固定成本（`F_n`）与延迟可行性。建议 B 阶段在计算形态推荐中保留“触发前置配套条件”提示（如“选 Event Functions 接 RDS 须计入 RDS Proxy 固定成本”），具体参数档位仍留给 D 阶段。

### 2. 哪些维度与 `计算形态` 频繁同时出现（强依赖 / 联动）？

| 共现 O1-v0 维度 | 共现条目数 | 涉及条目 | 联动关系说明 |
| --- | :---: | --- | --- |
| **`被路由的方式`** | 5 | COMP-05, 09, 10, 16, 18 | 强约束联动：Web Functions 自带公网 HTTPS 端点（无 PrivateLink），ECS Express Mode 自带 ALB，Event Functions 常经 API Gateway（受 10 MB 请求上限约束）或 ALB。计算形态往往直接收窄或决定路由方式，且与工作负载级唯一入口（I1/H3）强耦合。 |
| **`交互方式`** | 4 | COMP-04, 08, 09, 20 | 强依赖：离散事件/队列/流强烈指向 Event Functions；持久 WebSocket 指向 Fargate/EC2（或网关层托管）；超长任务与下游背压需在“改交互（拆异步/编排/削峰）+ Event Functions”与“保持同步/连续计算 + Fargate/EC2”之间联合决策。 |
| **`拆分粒度`** | 3 | COMP-05, 08, 17 | 联动：选 Event Functions 倾向单位内按端点/事件拆细（防肥函数冷启动）；选 Web Functions 或 Fargate 则更适合 1 单位 = 1 部署单元整体迁出。 |
| **`数据层`** | 2 | COMP-13, 15 | 局部强依赖：关系型数据库（H5 方案 A）的高并发连接问题直接影响 Event Functions 的可行性与固定成本；本地/进程内状态依赖直接制约是否可无状态化迁移。 |
| **`是否拆出`** | 2 | COMP-13, 19 | 边界关联：难以无状态化或强依赖 OS 控制的核心模块倾向留在单体（EC2），从而在 B2 同时决定“不拆出”与“EC2”。 |

**对 O1-v0 的修订启示**：`计算形态` 与 `交互方式`、`被路由的方式`、`拆分粒度` 存在显著联动，印证了 Q4.7 已定的“B2 逐单位输出 Top-k 候选 → B4 结合依赖图与入口拓扑做全局一致性校验”机制的必要性；不宜把它们硬合并成一个维度，但种子条目应继续保留多维度标签以便交叉检索。

### 3. 四种 H4 候选在本地文档中的先验覆盖情况

| H4 候选形态 | 涉及条目数 | 依据充分度 | 依据充分的方面 | 依据薄弱点 / 后续补资料或实测需求 |
| --- | :---: | :---: | --- | --- |
| **`Lambda Event Functions`** | 18 | **充分** | 触发模型、200+ 集成、30 分钟超时、6 MB 同步载荷、128 MB–10 GB / 6 vCPU 联动配比、冷启动与缓解、VPC/ENI/RDS Proxy、按量计费、防肥函数。 | 与 `Web Functions` 在同类 Node.js I/O 密集 API 下的实际延迟/成本拐点，需实测验证。 |
| **`ECS Fargate / Express Mode`** | 19 | **较充分** | 与 Event Functions 的系统对比（长任务、任意容器语言、0.25–32 vCPU / 0.5–244 GiB 独立配比、常驻温热、VPC 原生网络、无 GPU、稳态成本优势）。 | ① `ECS Express Mode` 本地仅有高层简介，缺乏配额细节及其自带 ALB 与 I1 全局统一入口如何整合的说明（需补 ECS 文档）；② 缺少 `Fargate` vs `Web Functions` 的直接对比（`Fargate or Lambda?` 停留在 2026-08，未收录 Web Functions）。 |
| **`Lambda Web Functions`** | 18 | **中等（规格清、对比少）** | 2026-11 新文档规格完整：Node.js Arm64（Python 仅 Preview）、2 vCPU / 2 GB 固定规格、默认 64（上限 128）并发、active CPU 计费、900s 请求超时、10s init、512 MB 包/`/tmp`、无 WebSocket、半双工、公网端点无 PrivateLink。 | ① 本地文档**未给出请求体大小的硬上限**（仅写流式转发）；② 与 Fargate / EC2 相比，active CPU 计费的实际成本拐点与 Node 单线程 CPU 阻塞临界点完全没有定性/定量先验，必须靠实测建立。 |
| **`EC2`** | 16 | **偏薄弱（高层次多、直接对比少）** | 完整 OS 控制、400+–750+ 实例族、最高 448 vCPU / 24 TiB、GPU/专用加速器、高 IOPS 独立 EBS 卷与高网络带宽、稳态/重状态承载。 | 本地文档中 EC2 主要与 Lightsail/Beanstalk（非 H4）对比，缺少 **On-Demand 口径（H8）下 EC2 vs ECS Fargate vs Lambda Web Functions** 在普通 Web/API 单体组件上的性能与成本边界先验（去掉 RI/SP/Spot 折扣后，何时选 EC2 而非 Fargate 主要依赖硬件/OS 硬需求或实测成本曲线）。 |

---

## 四、本次整合解决的来源冲突汇总

1. **Lambda 中运行 Web 框架（`SEED-COMP-05`）**
   - **采用（新）**：2026-11 `Choosing an AWS compute service`（§8 L5583–5585、L5844）及 2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/02-design-playbook.md` L59/L67、`09-web-functions.md` L9–20）——推出 `Lambda Web Functions`，原生支持标准 Node.js HTTP Web 框架、多并发与 active CPU 计费。
   - **被取代（旧）**：2022 年 `Serverless Applications Lens`（§8 L5276）——建议避免在 Lambda 内跑 Web 框架路由、一律改用 API Gateway 原生路由（仅对 Event Functions 仍保留轻量化原则）。
2. **Lambda Event Functions 单次超时上限（`SEED-COMP-08`）**
   - **采用（新）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/02-design-playbook.md` L47、`01-overview-and-compute-primitives.md` L26/L109，引 DG p.1042、p.3623）——单次调用最长 **30 分钟（1,800 秒）**（与 `hybrid-migration-pipeline-design.md` C3 一致）。
   - **被取代（旧）**：2026-08/09 `Choosing an AWS serverless service`（§1 L599、L674、L682、L684、L836）与 `AWS Fargate or AWS Lambda?`（§8 L7337、L7358、L7405）——仍记载旧上限 **15 分钟**。
3. **Lambda Web Functions 运行时支持范围（`SEED-COMP-07` 说明）**
   - 2026-11-13 `Choosing an AWS compute service`（§8 L5588、L5844）称首发仅支持 Node.js；2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/09-web-functions.md` L100–104）补充 `python3.15` 已进入 **Preview**（明确标明不宜用于生产）。因此生产可用的 Web Functions 运行时仍按 Node.js（`nodejs24.x` / `nodejs26.x`，Arm64）界定。
