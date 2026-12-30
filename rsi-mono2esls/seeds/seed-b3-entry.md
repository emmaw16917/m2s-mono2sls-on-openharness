# 架构设计先验种子：入口拓扑、网络边界与 H7 认证承载（B3 Entry）

> **状态**：基线草案（2026-12-14，对应 `hybrid-migration-pipeline-design.md` Q6 / §4.2 B3）
> **范围**：覆盖 **B3 阶段** 的三大工作负载级决策——**入口拓扑**（工作负载级唯一入口，I1）、**网络边界与 VPC/NAT 拓扑**（对齐 H1 单主 AZ 修订与 C1），以及 **H7 认证语义承载**。候选入口空间严格限定为 **I2**：
> `① API Gateway 在前（HTTP API / REST API / WebSocket API）`、`② ALB 在前`、`纯 Serverless 入口（含 Lambda Web Functions 自带端点 / Function URL）`，以及正交可组合的内部触发形态 `④ 单体内部触发（Branch by Abstraction）`。
> **已排除**：`③ 单体自做 HTTP 反向代理`（I2 已砍掉）、CloudFront / Edge-optimized 端点 / Global Accelerator / 多 Region / Local Zones / Outposts / Wavelength（H1）、多 AZ 高可用冗余设计（H1/H7，仅按服务最低要求提供多 AZ 子网）、AppSync（仅在 A1 检出对外契约原本就是 GraphQL 时作特例，不入常规枚举）、以及 D 阶段细粒度网络/限流调优参数。
> **冲突处理原则**：来源冲突以最新文档为准（2026-11-27 Lambda / API Gateway Developer Guides > 2026-08/09 Decision Guides > 2025 Networking Decision Guide > 2023 Decomposing Monoliths > 2022 Serverless Lens）；被取代的旧建议仅记入 `被取代的旧出处` 备查。
> **资料简称**：`merged v2` 指 `aws architecture reference (merged v2).md`；`apigateway-dg-kb/...`、`lambda-dg-kb/...` 指同目录下对应知识库文件；`decomposing-monoliths.pdf` 指 `modernization-decomposing-monoliths.pdf`。

---

## 一、种子条目总览（共 14 条）

| ID | 核心判断（简述） | 关联入口/边界候选 | 共现维度 |
| --- | --- | --- | --- |
| SEED-ENTRY-01 | H3 下工作负载级唯一对外入口，砍掉 ③ 单体反代 | ① API Gateway / ② ALB / 纯 Serverless | 被路由的方式 |
| SEED-ENTRY-02 | 存在 >10 MB 直传、>30s 同步请求或 Socket.IO/粘性 WebSocket → 硬选 ② ALB 在前 | ② ALB / ① API Gateway | 被路由的方式、计算形态 |
| SEED-ENTRY-03 | 选 ② ALB 在前时，路由到 Lambda 目标组的接口须满足请求与响应均 ≤ 1 MB（I4 硬限） | ② ALB / Lambda Event Functions | 被路由的方式、计算形态 |
| SEED-ENTRY-04 | 混合架构优先评估 ② ALB 在前复用既有 ALB；仅特定条件下选 ① API Gateway 在前 | ② ALB / ① API Gateway（VPC Link） | 被路由的方式 |
| SEED-ENTRY-05 | 纯 Serverless 默认 API Gateway HTTP API；单 Web Functions 用自带端点，高稳态 ≤1 MB 可备选 ALB | HTTP API / Web Functions 端点 / Function URL / ALB | 被路由的方式、计算形态 |
| SEED-ENTRY-06 | API Gateway 内默认 HTTP API，仅需独有管理/安全特性选 REST API，双向实时配 WebSocket API；H1 下统一 Regional | HTTP API / REST API / WebSocket API | 被路由的方式、交互方式 |
| SEED-ENTRY-07 | 无法在边界拦截的深层依赖 → 组合 ④ 单体内部触发（Branch by Abstraction），但避开强数据一致性边界 | ④ 单体内部触发 / ① / ② | 被路由的方式、交互方式 |
| SEED-ENTRY-08 | API Gateway 对 Lambda 默认 Proxy 集成；无自定义逻辑的直连转发优先 Service Proxy / 私有集成 | ① API Gateway / Lambda / ALB | 被路由的方式、交互方式 |
| SEED-ENTRY-09 | 遵循 H1 单主 AZ 集中放置，托管 DB/计算/NAT/压测机落主 AZ 私有子网，规避跨 AZ 费与冗余固定件 | VPC / 主 AZ / ALB | 网络边界 |
| SEED-ENTRY-10 | 仅需访问 VPC 资源的 Lambda 才入 VPC；S3/DynamoDB 走免费 Gateway Endpoint，非必要不建 NAT Gateway | VPC / Gateway Endpoint / Interface Endpoint / NAT | 网络边界、计算形态 |
| SEED-ENTRY-11 | Lambda Web Functions 仅公网入站、无 PrivateLink（C1），不可作 VPC 私有集成目标 | Web Functions 端点 / VPC Egress Connector | 网络边界、计算形态 |
| SEED-ENTRY-12 | 无状态 JWT/OIDC/Token → 网关 Authorizer 或服务内嵌验签；API Key 仅作计量限流，绝不当认证 | API Gateway Authorizer / ALB / 内嵌鉴权库 | 认证承载 |
| SEED-ENTRY-13 | 有状态 Session/Cookie → 外置共享 Session 并保持 Cookie 头不变，避免依赖 ALB 粘性会话 | 共享 Session 存储 / ALB / API Gateway | 认证承载、数据层 |
| SEED-ENTRY-14 | 重耦合鉴权与复杂权限上下文 → 保留鉴权路由在单体侧或走 ④ 单体内部触发，不强行拆离 | ④ 单体内部触发 / 留存单体 | 认证承载、是否拆出 |

---

## 二、入口拓扑、网络边界与认证承载先验种子条目

### SEED-ENTRY-01
- **维度标签**：`入口拓扑`、`被路由的方式`
- **服务标签**：`API Gateway HTTP API`、`API Gateway REST API`、`ALB`、`Lambda Web Functions`、`Lambda Function URL`、`EC2`
- **情境**：单体拆分为混合架构或纯 Serverless 架构后，多个后端单元（留存单体、Fargate、Lambda）并存，需在保持对外 API 契约不变（H3：客户端仅访问原有主机名与路径前缀）的前提下承接全部外部流量。
- **倾向**：在工作负载级一次性选定**唯一对外入口**（① API Gateway 在前、② ALB 在前，或纯 Serverless 唯一入口）；各拆出服务仅作为该唯一入口之后的路由目标，不向客户端暴露多个独立地址；明确排除 ③ 由留存单体自做 HTTP 反向代理的方案。
- **理由**：H3 要求对外可见入口唯一；若由留存单体承担反向代理，已拆出服务的流量仍须穿过单体进程，消耗单体 CPU、迫使单体按全量流量扩容并增加网络跳数；采用独立边界代理（Strangler Fig 的 Coexist 形态）或托管入口可将路由与业务解耦，但须确保边界代理自身不成为性能瓶颈或单点。
- **出处**：`merged v2` §10 PERF04-BP04（L9137）、附录 A2 六边形架构（L11949）；`decomposing-monoliths.pdf` Strangler fig pattern（PDF pp.15–17，正文 pp.12–14）；设计约束 H3 / I1 / I2（`hybrid-migration-pipeline-design.md` §1、Q6.2、Q6.6）。

### SEED-ENTRY-02
- **维度标签**：`入口拓扑`、`被路由的方式`、`计算形态`
- **服务标签**：`ALB`、`API Gateway HTTP API`、`API Gateway REST API`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：在 H3 禁止修改对外上传或通信协议的前提下，应用存在同步请求体超过 10 MB 的大文件直传（如媒体上传）、超过 29–30 秒的同步 HTTP 请求，或依赖自定义协议/粘性长连接（如 Socket.IO）的实时通道。
- **倾向**：**硬性选择 ② ALB 在前**（将大载荷、长同步或粘性 WebSocket 路由至 Fargate / EC2 目标组，其余轻接口按需分流）；排除 ① API Gateway 在前。
- **理由**：API Gateway HTTP API / REST API 对同步请求体有 10 MB 硬上限，集成超时硬上限为 29 秒（REST 默认）/ 30 秒（HTTP API 最大），且不支持 Socket.IO 粘性长连接；ALB 作为七层负载均衡器无 10 MB 请求体或 30 秒集成超时硬限，原生支持 HTTP/HTTPS/WebSocket/gRPC 与按路径/头转发。
- **出处**：`merged v2` §3 REL05-BP05（L1572）、§8 Choosing an AWS compute service（L5625）、§10 PERF04-BP04（L9139、L9149）、PERF04-BP05（L9191）；`apigateway-dg-kb/04-traffic-performance-and-quotas.md` §6–7（L51–55、L62–63，引 DG p.1589、p.1593）；设计约束 H3 / C2（`hybrid-migration-pipeline-design.md` §2、§4.2 B3）。

### SEED-ENTRY-03
- **维度标签**：`入口拓扑`、`被路由的方式`、`计算形态`
- **服务标签**：`ALB`、`Lambda Event Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：工作负载已选定 ② ALB 在前，计划通过 ALB 监听器规则将部分拆出接口直接转发至 Lambda 目标组（ALB → Lambda）。
- **倾向**：仅将**请求体与响应体均不超过 1 MB** 的轻量同步接口路由至 Lambda 目标组；若存在 1–6 MB 载荷的同步接口，须将其留在 Fargate / EC2 目标组，或在工作负载级改评估 ① API Gateway 在前（支持 1–6 MB 载荷进 Event Functions）。
- **理由**：AWS ALB 将 Lambda 作为目标时，**请求体与响应体上限均为 1 MB，属于固定硬限额且不可申请调高**（远低于 Event Functions 自身的 6 MB 同步上限）；超限会直接报错，破坏 H3 功能等价。
- **出处**：AWS Elastic Load Balancing（ALB）官方文档 `Lambda functions as targets`（I4 已核实，见 `hybrid-migration-pipeline-design.md` Q6.6 I4、§4.2 B3）；`lambda-dg-kb/02-design-playbook.md` §5.1（L127，引 DG p.1707）。

### SEED-ENTRY-04
- **维度标签**：`入口拓扑`、`被路由的方式`
- **服务标签**：`ALB`、`API Gateway HTTP API`、`API Gateway REST API`、`ECS Fargate / Express Mode`、`EC2`、`Lambda Event Functions`
- **情境**：迁移后为“留存单体 / Fargate + 部分拆出 Lambda”的混合架构，不存在 API Gateway 独有功能的硬性需求，且路由至 Lambda 的接口满足 I4 的 1 MB 载荷上限。
- **倾向**：优先评估 **② ALB 在前**（复用留存单体或 Fargate 既有的 ALB，通过监听器规则按路径分流至 Lambda、Fargate 或留存单体目标组）；仅当主体流量落在 Lambda 且留存单体极少、或需要 1–6 MB 载荷进 Event Functions、或需要 API Gateway 原生 Authorizer / 按请求计费优势显著超过 ALB 固定小时费时，再选 **① API Gateway 在前**（通过经 VPC Link 的私有集成连接 VPC 内留存单体/Fargate 的 ALB/NLB）。
- **理由**：混合架构若在既有 ALB 之前再叠一层 API Gateway，会同时引入双层网关延迟跳数、API Gateway 按请求费用与 VPC Link 配置复杂度；复用单层 ALB 可减少一跳且避免新增额外固定件。反之，当留存单体占比极小或需要统一网关鉴权/限流时，API Gateway 私有集成（HTTP API 支持 ALB/NLB，REST API 仅支持 NLB）可在不增加 Lambda 中转跳的前提下直连私网后端。
- **出处**：`merged v2` §8 Choosing an AWS compute service（L5625）、§10 PERF04-BP04（L9137、L9139）、§10 SL Direct integrations（L9351、L9358）；`decomposing-monoliths.pdf` Strangler fig pattern（PDF p.16，正文 p.13）；`hybrid-migration-pipeline-design.md` §4.2 B3。

### SEED-ENTRY-05
- **维度标签**：`入口拓扑`、`被路由的方式`、`计算形态`
- **服务标签**：`API Gateway HTTP API`、`Lambda Web Functions`、`Lambda Function URL`、`ALB`、`Lambda Event Functions`
- **情境**：单体全部拆出或整体迁入 Serverless 计算（无留存 EC2/Fargate），需为纯 Serverless 工作负载选择唯一对外入口。
- **倾向**：多函数 Event Functions 架构默认选 **API Gateway HTTP API（Regional）**；若整个应用为单个 Node.js 标准 HTTP Web 框架并整体迁入 `Lambda Web Functions`，直接使用其自带的 **HomeRegion HTTPS 端点**（无需前置 API Gateway）；若仅存在单一 Event Function 且无需 API 管理、多路由或网关 Authorizer，可选 **Lambda Function URL**；若流量高度持续稳态且全接口请求/响应均 ≤ 1 MB，保留 **ALB → Lambda** 作为成本备选。
- **理由**：HTTP API 在 API Gateway 中延迟和成本最低，原生适合多函数路由；Web Functions 自带托管 HTTPS 端点并由框架原生路由，前置 API Gateway 会徒增延迟与请求费；Function URL 无额外网关费用但仅面向单函数；ALB 按小时 + LCU 计费，在高稳态请求量下可能低于按请求线性计费的 API Gateway，但受限于 I4 的 1 MB 硬上限。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L608、L611、L740）、§10 SL Amazon API Gateway（L9291、L9302）；`apigateway-dg-kb/01-overview-and-api-types.md` §2–4（L20、L61、L67，引 DG pp.12–14、pp.24–27）；`lambda-dg-kb/09-web-functions.md` §1–3（L11–12、L20、L32–34，引 DG pp.2673–2677）。
- **被取代的旧出处**：`merged v2` §8 Serverless Applications Lens - AWS Lambda（L5276，2022 年建议“一律使用 API Gateway 原生路由而非在 Lambda 中运行 Web 框架路由”——仅对 Event Functions 保持有效；对 2026 年推出的 `Lambda Web Functions` 已被其自带端点 + 原生框架路由模式取代）。

### SEED-ENTRY-06
- **维度标签**：`入口拓扑`、`被路由的方式`、`交互方式`
- **服务标签**：`API Gateway HTTP API`、`API Gateway REST API`、`API Gateway WebSocket API`
- **情境**：已决定以 API Gateway 作为入口，需在 HTTP API、REST API 与 WebSocket API 之间选型，并确定端点类型。
- **倾向**：常规无状态 HTTP/REST 接口默认选 **HTTP API**；仅当明确需要 **REST API 独有能力**（API Keys + Usage Plans 按客户端计量限流、网关级响应缓存、请求 JSON Schema 验证、VTL 请求体转换、AWS WAF、Resource Policy、Private API 或网关级 X-Ray 追踪）时才选 **REST API**；若应用存在原生 WebSocket 双向实时推送需求且后端希望无状态按消息触发，配套 **WebSocket API**（由网关持连接，后端按消息调用）。在 H1（单 Region、用户与压测机同 Region）下，端点类型统一选 **Regional**，禁用 Edge-optimized（排除 CloudFront）。
- **理由**：HTTP API 是低成本、低延迟的轻量代理，不应无脑默认 REST API；但 HTTP API 明确缺失上述 API 管理与安全特性，需在需求核对后决定。同 Region 访问时，Regional 端点默认开启 HTTP/2 且不经过 CloudFront 绕路，延迟最低。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L608–609、L612、L740）、§10 SL Amazon API Gateway（L9285–9303）；`apigateway-dg-kb/01-overview-and-api-types.md` §2–4（L19–25、L29–69，引 DG pp.12–14、pp.24–27、p.1358）；`apigateway-dg-kb/04-traffic-performance-and-quotas.md` §5（L43–47）；`apigateway-dg-kb/05-http-and-websocket-apis.md` §7–8（L60–67、L78–82，引 DG p.1358）；`apigateway-dg-kb/08-design-playbook-and-index.md` §3（L59–60）。

### SEED-ENTRY-07
- **维度标签**：`入口拓扑`、`被路由的方式`、`交互方式`
- **服务标签**：`EC2`、`ECS Fargate / Express Mode`、`Lambda Event Functions`
- **情境**：待拆出的组件位于单体调用栈深处、存在上游内部调用依赖、或与单体前置逻辑/鉴权深度耦合，无法在外部 HTTP 边界直接按路径拦截路由。
- **倾向**：采用 **④ 单体内部触发（Branch by Abstraction）**，与外部唯一入口（① 或 ②）正交组合——请求仍由唯一入口送达留存单体，在单体内建立抽象接口作为代理，由单体通过同步 SDK/HTTP 或异步消息（SQS / EventBridge）调用外部拆出服务；但若组件可在外部边界直接拦截且无强耦合，优先由唯一入口直接路由，不绕经单体。
- **理由**：Branch by Abstraction 专为无法在边界拦截的深层组件设计，可在不改变外部 API 契约的前提下替换内部实现；但其代价是需修改单体代码、请求仍先经单体（占用单体容量并多一跳），且**不适用于涉及跨边界强数据一致性**的模块。
- **出处**：`decomposing-monoliths.pdf` Branch by abstraction pattern（PDF pp.17–20，正文 pp.14–17）；设计约束 I2（`hybrid-migration-pipeline-design.md` Q6.3–Q6.6、§4.2 B2/B3）。

### SEED-ENTRY-08
- **维度标签**：`入口拓扑`、`被路由的方式`、`交互方式`
- **服务标签**：`API Gateway HTTP API`、`API Gateway REST API`、`Lambda Event Functions`、`ALB`
- **情境**：采用 API Gateway 路由至后端服务时，需决定集成方式（Lambda Proxy、Custom 非代理、AWS Service Proxy 或私有集成）。
- **倾向**：对接 Lambda 的业务路由默认选 **Lambda Proxy 集成**；仅在遗留迁移确需网关层轻量协议适配时评估 Custom 集成（禁止在 VTL mapping template 中堆砌复杂业务逻辑）；当接口无需自定义计算逻辑、仅将数据写入托管服务（如 SQS/Firehose/DynamoDB）或转发至 VPC 内私网后端（ALB/NLB）时，优先 **AWS Service Proxy 或 API Gateway 私有集成**，省去无意义的“胶水 Lambda”。
- **理由**：Proxy 集成透传完整请求上下文、配置和调试最简；直连集成消除了额外 Lambda 调用费、冷启动与网络跳数，但复杂 VTL 映射会显著增加调试与维护成本，需权衡逻辑复杂度。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L740）、§10 SL Direct integrations（L9330、L9337–9344、L9351、L9358）；`apigateway-dg-kb/02-rest-api-design.md` §3–4（L41–54、L62–63，引 DG pp.297–500）；`apigateway-dg-kb/08-design-playbook-and-index.md` §4（L77）。

### SEED-ENTRY-09
- **维度标签**：`网络边界`、`入口拓扑`
- **服务标签**：`ALB`、`EC2`、`ECS Fargate / Express Mode`、`Lambda Event Functions`
- **情境**：在单 Region、不研究多 AZ 高可用的约束下（H1 修订），需要规划 VPC 子网、托管数据库、留存单体/Fargate、附着 VPC 的 Lambda、NAT（若必需）及压测机的 AZ 放置。
- **倾向**：按 AWS 服务最低要求提供多 AZ 子网（如 ALB、RDS/Aurora DB Subnet Group、Web Functions Egress Connector 要求 ≥2 AZ），但将**允许指定 AZ 的计算实例、托管数据库实例、NAT 及压测机原则上集中放置在单一主 AZ**；托管 DB、留存单体/Fargate 与需访问它们的 Lambda 均置于同 VPC 私有子网；ALB 目标组可按需评估关闭跨 AZ 负载均衡以保持区域内本地路径。
- **理由**：同 AZ 内私有 IP 通信零数据传输费且延迟最低；跨 AZ 流量双向按 GB 计费，多 AZ 部署冗余 NAT Gateway 还会成倍增加改版固定成本 `F_n` 并引入跨区延迟抖动。
- **出处**：`merged v2` §10 PERF04-BP04（L9143、L9154）、COST04-BP01（L9413）、COST04-BP02（L9450）、COST04-BP03（L9504、L9507）；`lambda-dg-kb/11-security-iam-networking-and-governance.md` §3（L50–53，引 DG pp.1058–1105）；设计约束 H1 修订（`hybrid-migration-pipeline-design.md` §1、§4.2 B3）。

### SEED-ENTRY-10
- **维度标签**：`网络边界`、`计算形态`
- **服务标签**：`Lambda Event Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：架构中包含 VPC 私有子网内的计算组件（附着 VPC 的 Lambda、Fargate、EC2），且部分组件需访问 S3、DynamoDB 或其他 AWS 托管 API，需决定 VPC 附着范围与出站连通方案。
- **倾向**：① 无需访问 VPC 内私有资源（如 RDS/ElastiCache/私有单体）的 Lambda **不要附着 VPC**；② VPC 私有子网组件访问 S3 或 DynamoDB 时，统一配置**免费的 Gateway VPC Endpoint**；③ 若工作负载无出公网访问第三方 API 的刚需，**不要创建 NAT Gateway**；④ 仅当私有子网组件需调用少量其他 AWS 服务（如 SQS/SNS/Secrets Manager）且无公网需求时，对比 **Interface VPC Endpoint（PrivateLink）** 与单主 AZ NAT Gateway 的固定小时费及每 GB 处理费后择优。
- **理由**：Lambda 附着 VPC 后默认无公网访问能力（即便放入公网子网也无法直连互联网），只能经 NAT Gateway 或 VPC Endpoint 出站；Gateway Endpoint 零额外费用；NAT Gateway 同时收取固定小时费与每 GB 数据处理费，若非必需而盲目创建会直接抬高改版固定成本 `F_n`、恶化低负载成本拐点。
- **出处**：`merged v2` §10 SL Leverage VPC endpoints（L9310–9316）、COST04-BP01（L9417）、COST04-BP03（L9505–9507）；`lambda-dg-kb/02-design-playbook.md` §6（L146，引 DG pp.1058–1105）；`lambda-dg-kb/11-security-iam-networking-and-governance.md` §3（L50–56，引 DG p.1058、p.1081）。

### SEED-ENTRY-11
- **维度标签**：`网络边界`、`入口拓扑`、`计算形态`
- **服务标签**：`Lambda Web Functions`、`API Gateway HTTP API`、`API Gateway REST API`、`ALB`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：计划在混合架构中使用 `Lambda Web Functions`，面临将其置于 VPC 内做纯私有后端（经 VPC Link / PrivateLink / ALB 内部转发）还是公网入站的选择，以及其访问 VPC 内数据库/单体的出站连通需求。
- **倾向**：**禁止将 `Lambda Web Functions` 用作 VPC 私有入站目标或 PrivateLink 后端**；Web Functions 仅可作为公网可达的 HTTPS 端点（且必须启用 Endpoint 级认证 `IamAuth` 或 `ApplicationManaged`）；若需从 Web Functions 出站访问 VPC 内的 RDS/单体，须配置 `egress network connector`（限 `HomeRegion` 端点，要求 ≥2 AZ 子网）。凡要求纯 VPC 私有入站的组件，改选 Fargate / EC2 或私网调用的 Event Functions。
- **理由**：Web Functions 不运行在客户 VPC 内，其入站 HTTPS 端点天然公网可达且明确不支持 PrivateLink 或 VPC 内入站；若无严格 Endpoint 认证而将其挂在网关之后，公网端点可能被直接绕过访问，违反 H7 安全不弱于单体的约束。
- **出处**：`lambda-dg-kb/09-web-functions.md` §6（L67–77，引 DG pp.2726–2739）、§11（L126–132，引 DG pp.2768–2798）；`lambda-dg-kb/11-security-iam-networking-and-governance.md` §8（L105–110）；设计约束 C1 / H7（`hybrid-migration-pipeline-design.md` §2、§4.2 B3）。

### SEED-ENTRY-12
- **维度标签**：`认证承载`、`入口拓扑`
- **服务标签**：`API Gateway HTTP API`、`API Gateway REST API`、`ALB`、`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`
- **情境**：原单体采用无状态令牌认证（如 JWT、OIDC、自定义 Bearer Token），拆出后须在 H3（不改客户端认证头）与 H7（认证语义不弱于单体）前提下承载鉴权。
- **倾向**：① 入口为 API Gateway 且令牌符合标准 OIDC/JWT 时，HTTP API 优先原生 **JWT Authorizer**（无需额外 Lambda 调用）；自定义格式或非标准验签用 **Lambda Authorizer**（并配置与令牌过期/撤权周期匹配的缓存 TTL）；② 入口为 ALB 或直接走 Web Functions（`ApplicationManaged`）时，在各拆出服务中通过**内嵌共享鉴权库**本地验签，原样保留 `Authorization` 请求头；③ 严格区分认证与计量——**REST API Key 仅用于 Usage Plan 计量与限流，绝不可替代身份认证**，CORS 亦非认证。
- **理由**：无状态令牌天然可在入口网关统一校验或在无状态服务内本地验签，无需回源单体；原生 JWT Authorizer 可在网关层直接拦截未认证流量避免后端计费，而内嵌验签可在 ALB/Web Functions 路径下省去额外鉴权跳数。
- **出处**：`apigateway-dg-kb/03-auth-and-access.md` §1–5、§8（L9–15、L19–28、L38–54、L75–78，引 DG pp.24–26、pp.1013–1130、pp.1254+、pp.1332–1339）；`apigateway-dg-kb/08-design-playbook-and-index.md` §3（L61）；`lambda-dg-kb/09-web-functions.md` §11（L126–132，引 DG pp.2768–2798）；`lambda-dg-kb/11-security-iam-networking-and-governance.md` §7（L93–101，引 DG pp.3046–3047）。

### SEED-ENTRY-13
- **维度标签**：`认证承载`、`数据层`、`入口拓扑`
- **服务标签**：`ALB`、`API Gateway HTTP API`、`API Gateway REST API`、`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：原单体在进程内存或本地磁盘维护有状态 Session，并通过浏览器 `Cookie` 识别登录用户；拆出部分路由到无状态 Lambda 或多实例 Fargate/EC2 后，须保证客户端 Cookie 契约不变（H3）且登录态跨组件一致（H7）。
- **倾向**：将 Session 数据**外置到共享存储**（优先复用 H5 方案 A 托管主库的 session 表，或按延迟需求选用共享缓存 / 轻量 DynamoDB 状态表），由各拆出服务内嵌中间件或网关 Request Lambda Authorizer 统一读取验证，并**保持原有 Cookie 头名称与透传行为不变**；避免依赖 ALB 粘性会话（Sticky Sessions）来维持跨请求登录态。
- **理由**：本地内存 Session 将用户绑定到单个计算节点，不仅导致无状态 Lambda 无法读取登录态，也会阻碍 Fargate/EC2 自由水平扩缩与节点替换；ALB 粘性会话会覆盖负载均衡算法导致热点节点倾斜，且对无状态 Lambda 目标无效。外置共享 Session 虽增加一次网络读取，但是混合与 Serverless 架构实现等价有状态认证的必要前提。
- **出处**：`merged v2` §3 REL05-BP06（L1577–1609）、§10 PERF04-BP04（L9152）；`apigateway-dg-kb/03-auth-and-access.md` §5（L47–48）；`hybrid-migration-pipeline-design.md` §4.2 B2/B3。

### SEED-ENTRY-14
- **维度标签**：`认证承载`、`入口拓扑`、`是否拆出`
- **服务标签**：`EC2`、`ECS Fargate / Express Mode`、`ALB`、`API Gateway HTTP API`、`API Gateway REST API`、`Lambda Event Functions`
- **情境**：单体的登录签发、复杂多表 RBAC/ACL 权限校验链或遗留加密会话机制与单体内部领域模型深度耦合，难以在 B/C 阶段无损剥离为轻量无状态验签或独立 Authorizer。
- **倾向**：将登录、会话签发及重耦合鉴权路由**保留在留存单体侧**（由唯一入口 ① 或 ② 路由至单体）；若某项深层计算或异步业务必须拆出但强依赖上述鉴权上下文，优先采用 **④ 单体内部触发（Branch by Abstraction）**——由单体完成鉴权后再通过内部受信任通道（`sync-sdk` / `sync-http` / 异步消息）透传已校验的身份上下文，或暂留单体不强行拆离。
- **理由**：在 H7（安全不弱于单体）与 H3（契约等价）约束下，强行重写或简化高耦合鉴权逻辑极易引入越权漏洞或破坏既有行为；以留存单体作为鉴权边界并配合 Branch by Abstraction 拆出深层计算，可在不削弱安全语义的前提下降低重构风险。
- **出处**：`decomposing-monoliths.pdf` Branch by abstraction pattern（PDF pp.17–19，正文 pp.14–16）；设计约束 H7（`hybrid-migration-pipeline-design.md` §1、§4.2 B1/B3）。

### SEED-ENTRY-15
- **维度标签**：`入口拓扑`、`网络边界`、`成本地板`、`服务组凝聚`
- **服务标签**：`ALB`、`AWS Cloud Map`、`ECS Fargate / Express Mode`、`Lambda Event Functions`
- **情境**：内部调用方（如同任务 sidecar worker 或 VPC 内异步 Lambda）仅需访问 `core-api` 的受信任 `/internal/*` 通道，且公网入口已通过 `PublicAlb` 显式拦截 `/internal/*` 返回 `404`（满足 H7 安全边界）；同时没有跨服务 L7 路径路由、慢启动或加权灰度需求。
- **倾向**：**取消独立的 `InternalAlb`**（省 `$0.0225/h ≈ $16.43/mo`）；同任务凝聚的 sidecar 直接通过 **`http://127.0.0.1:<port>`** 回环调用，VPC 内其他服务/Lambda 通过 **AWS Cloud Map 私有 DNS 命名空间**（`$0.00068/h ≈ $0.50/mo`，A 记录指向任务私网 ENI IP）发现并直连，安全组仅放行调用方 SG 访问内部端口。
- **理由**：第二个常驻 ALB 会白增一份与单体无关的固定运行地板 `F_n`，且在 `core-api` 与 `snapshot-worker` 凝聚后完全失去存在必要；Cloud Map 私有 DNS 保持 `/internal/*` 全程不出 VPC，同时将内部服务发现固定成本降低 **~97%**。
- **出处**：`linkding-pg-v11-01` `DA-ASV2-COALESCE` 实测消融（`eval/da_asv2_coalesce_comparison.json`：移除 `InternalAlb` 并改用 `linkding-da-asv2-coalesce.local` Cloud Map 私有 DNS，`/internal/*` 公网返回 404，98/98 功能等价通过，月省 `$15.93`）。

### SEED-ENTRY-16
- **维度标签**：`网络边界`、`VPC/NAT`、`成本地板`、`异步安全`
- **服务标签**：`NAT Gateway`、`VPC Interface Endpoint`、`VPC Gateway Endpoint`、`ECS Fargate / Express Mode`、`Lambda Event Functions`
- **情境**：混合/Serverless 栈在 B3/C2 阶段默认创建了主 AZ `NAT Gateway`（`$0.045/h ≈ $32.85/mo`），但应用**不存在**“固定公网出口 IP 白名单”或“计算层禁止公网 IP 合规”硬约束，且私有子网内的 VPC Lambda 仅需访问 S3、DynamoDB、RDS 与 SQS。
- **倾向**：**消除 `NAT Gateway`**，替换为：① 免费的 **S3 / DynamoDB Gateway Endpoint**（`$0`）；② 1-AZ **SQS VPC Interface Endpoint**（`$0.01/h ≈ $7.30/mo`，仅当私有 VPC Lambda 需要主动 `SendMessage` 时配置；凭据优先经部署期 env 注入避免额外 Secrets Manager VPCE）；③ 需拉取 ECR/日志的 Fargate 服务放入公有子网并启用 `assignPublicIp=true`（安全组严格仅放行 ALB 与内部调用方 SG）。**强制伴随护栏**：无 NAT 私有子网中的 VPC Lambda **必须显式关闭不可达的外部 HTTP 抓取**（如 favicon/网页外链拉取开关置 `0`），防止连接超时挂死至函数 `timeout` 造成计费暴涨与队列积压。
- **理由**：单台 NAT Gateway 的 `$32.85/mo` 固定费足以吞掉中小应用几乎全部缩零收益；用 1-AZ SQS VPCE + 免费 Gateway Endpoints 可保留私网安全边界并将网络固定成本削减 **~78%**（`-$25.55/mo`）。实测同时证明：若遗漏关闭外网抓取，无 NAT Lambda 会稳定挂死 `180 s` 超时（`t1.gstatic.com` ConnectTimeout）。
- **出处**：`linkding-pg-v11-01` `DA-ASV2-COALESCE` 实测消融（`eval/da_asv2_coalesce_comparison.json`：移除 NAT 改用 1-AZ SQS VPCE + `LD_ENABLE_REFRESH_FAVICONS=0`，98/98 功能等价通过、`F_n` 降至 `$125.69/mo` 含网络辅助）。

---

## 三、B3 维度覆盖与本地文档依据评估

| B3 子域 | 涉及条目 | 依据充分度 | 依据充分的方面 | 依据薄弱点 / 后续补资料或实测需求 |
| --- | --- | :---: | --- | --- |
| **入口硬约束与混合拓扑选型** | ENTRY-01 ~ 08 | **较充分** | API Gateway（HTTP/REST/WebSocket）特性与配额（10 MB、29s/30s、Regional vs Edge）、私有集成、Service Proxy、Strangler Fig 与 Branch by Abstraction 模式、I4 的 ALB → Lambda 1 MB 硬上限均已核实。 | ① 本地文档缺少 **ALB vs API Gateway HTTP API** 在混合架构与纯 Serverless 高稳态下的端到端延迟与成本拐点对比（需靠 E 阶段实测与 D-arch 校准）；② `Lambda Web Functions` 仅说明请求体流式转发，未明确公开请求体硬上限（与 `seed-pilot-compute.md` 发现一致）。 |
| **网络边界与 VPC/NAT 拓扑** | ENTRY-09 ~ 11 | **充分** | 同 AZ 零跨区费、跨 AZ 双向计费、S3/DynamoDB 免费 Gateway Endpoint、Interface Endpoint vs NAT Gateway 成本对比、Lambda VPC 无默认公网、Web Functions 仅公网入站与 Egress Connector 要求均有明确出处。 | 私有子网访问多个 AWS API（如 SQS + SNS + Secrets Manager）时，多个 Interface Endpoint 固定费 vs 单主 AZ NAT Gateway 固定费 + 流量费的精确盈亏平衡点需在 B4 一阶成本模型中按公开单价核算。 |
| **H7 认证语义承载** | ENTRY-12 ~ 14 | **中等（网关强、单体迁移偏薄弱）** | API Gateway（JWT/Cognito/Lambda Authorizer/API Key 边界）、Web Functions（`IamAuth`/`ApplicationManaged`）与 REL05-BP06 外置 Session 均有清晰官方依据。 | 本地文档缺少针对**混合架构共享遗留 Cookie/Session** 时，“Request Lambda Authorizer 统一校验”与“各服务内嵌鉴权中间件”在冷启动、延迟与缓存一致性上的实测对比，需在后续基准迁移中补充 Case Note。 |

---

## 四、本次整合解决的来源冲突与文档空白汇总

1. **Lambda 中运行 Web 框架与入口路由（`SEED-ENTRY-05`）**
   - **采用（新）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/09-web-functions.md` §1–3）——推出 `Lambda Web Functions`，自带托管 HTTPS 端点并由标准 Web 框架原生处理路由，无需强行前置 API Gateway。
   - **被取代（旧）**：2022 年 `Serverless Applications Lens`（`merged v2` §8 L5276）——建议一律使用 API Gateway 原生路由而非在 Lambda 中运行 Web 框架路由（该建议现仅保留适用于 `Lambda Event Functions`）。
2. **多 AZ 高可用默认建议 vs H1 单主 AZ 修订（`SEED-ENTRY-09`、`SEED-ENTRY-10`）**
   - AWS 文档（如 `merged v2` §10 SL Leverage VPC endpoints L9316、`lambda-dg-kb/11-security-iam-networking-and-governance.md` §3 L56）默认以双 AZ 冗余 NAT Gateway 为高可用基线；本流水线按 **H1 修订**（不研究多 AZ 高可用），在满足服务最低多 AZ 子网要求的前提下将计算、DB、NAT 与压测机集中于单一主 AZ，避免冗余固定费 `F_n` 与跨 AZ 流量费。
3. **本地文档空白补齐（`SEED-ENTRY-03`）**
   - `merged v2` 与本地 KB 均未收录 **ALB → Lambda 目标组的 1 MB 请求/响应体硬上限**（仅 `lambda-dg-kb/02-design-playbook.md` L127 提及 ALB target 为同步 push）；本文件依据 2026-12-14 核实的 AWS ALB 官方文档 `Lambda functions as targets` 补齐该硬约束（兑现 Q6.6 I4）。
