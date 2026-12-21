# 架构设计先验种子：D 阶段调优与数据层替换（Tuning & Data-Layer Replacement）

> **状态**：正式草案（2026-12-14，对应 `hybrid-migration-pipeline-design.md` §4.4 D 阶段与 §4.2 B2 种子规划）
> **范围**：覆盖 D 阶段两条明确边界的优化与替换先验——
> 1. **第一部分：D-local 局部性能与成本调优**（架构拓扑与主库引擎不变，由轻到重覆盖配置级与代码/中间件级调优）；
> 2. **第二部分：D-arch 数据层架构替换（H5）**（对 B2 预标注的 `d_arch_candidates` 试切 **DynamoDB**、**Aurora Serverless v2** 或 **Aurora DSQL**，与第一轮方案 A 形成消融对照）。
> **已排除**：H8（Savings Plans / Reserved Instances / Spot 等承诺折扣与购买选项）、H1（多 Region、CloudFront 边缘加速、Global Tables、跨 Region 复制与 DR）、H7（多 AZ 高可用冗余部署），以及 B 阶段计算形态/拆分边界/入口拓扑宏观选型（分属 `seed-pilot-compute.md` 与 B 阶段其他 seed）。
> **冲突处理原则**：来源冲突以最新文档为准（2026-11-27 Lambda / DynamoDB Developer Guide > 2026-11-24 Database Decision Guide / 2026-11-13 Compute Decision Guide > 2022 Serverless Applications Lens）；被取代的旧建议仅记入 `被取代的旧出处` 备查。
> **资料简称**：`merged v2` 指 `aws architecture reference (merged v2).md`；`lambda-dg-kb/...`、`dynamodb-dg-kb/...`、`wellarchitected-serverless-lens/...` 指同目录对应知识库文件。

---

## 一、种子条目总览（共 20 条）

### 1.1 第一部分：D-local 局部性能与成本调优（12 条）

| ID | 核心判断（简述） | 关联服务 | 调优层级 / 共现维度 |
| --- | --- | --- | --- |
| SEED-TUNE-01 | Lambda 内存与 CPU 同比联动：用 Power Tuning / Compute Optimizer 寻优，避免默认 128 MB | Lambda Event Functions | 配置级 / 计算形态 |
| SEED-TUNE-02 | 无 x86 指令集强依赖的计算层优先采用 Arm64 / AWS Graviton，并用流量分流实测验证 | Lambda / Fargate / EC2 | 配置级 / 计算形态 |
| SEED-TUNE-03 | 冷启动与 Init Duration 优化先做包体瘦身、函数拆分与精简 Extensions，再谈付费缓解 | Lambda Event Functions | 代码级 / 拆分粒度 |
| SEED-TUNE-04 | 利用执行环境复用在 handler 外初始化连接/SDK，开启 Keep-Alive 且禁存用户敏感状态 | Lambda Event Functions | 代码级 / 数据层 |
| SEED-TUNE-05 | 尾延迟击穿 SLO 时权衡 SnapStart（限 Java/Python/.NET 且有互斥约束）与 Provisioned Concurrency（付费） | Lambda Event Functions / Web Functions | 配置级 / 计算形态 |
| SEED-TUNE-06 | Lambda 超时设略高于实测耗时+瞬态余量；下游受限时用 Reserved Concurrency 限流但不切碎账号池 | Lambda Event Functions | 配置级 / 交互方式 |
| SEED-TUNE-07 | SQS/ESM 调大 BatchSize 与 Batching Window 摊薄调用开销，配 Partial Batch、事件过滤与 ≥6× Visibility Timeout | SQS / Lambda Event Functions | 配置级 / 交互方式 |
| SEED-TUNE-08 | 高并发 Lambda 访问关系库须配 RDS Proxy 复用连接；低并发或常驻容器应权衡其固定成本 `F_n` | RDS / Aurora / RDS Proxy / Lambda | 配置级 / 数据层 |
| SEED-TUNE-09 | 仅对读多写少、可容忍陈旧的热点数据加只读缓存，盯住 ≥80% 命中率与共享键粒度 | ElastiCache / API Gateway / 应用缓存 | 中间件级 / 数据层 |
| SEED-TUNE-10 | 关系库慢查询先看执行计划与索引（删冗余写放大索引、精简列与定期更新统计信息），勿盲目升配 | RDS / Aurora | 代码与库级 / 数据层 |
| SEED-TUNE-11 | 单 Region 下 API Gateway 用 Regional 端点（默认 HTTP/2）并按需开压缩；无逻辑透传改用直接集成或 SNS 过滤 | API Gateway / SNS / Lambda | 配置与集成级 / 被路由的方式 |
| SEED-TUNE-12 | 单主 AZ 内私网通信免跨 AZ 费；S3/DynamoDB 必配免费 Gateway Endpoint，Interface Endpoint 与 NAT 按成本权衡 | VPC / NAT Gateway / S3 / DynamoDB | 网络配置级 / 数据层 |

### 1.2 第二部分：D-arch 数据层架构替换（H5，8 条）

| ID | 核心判断（简述） | 关联服务 | 替换轴 / 共现维度 |
| --- | --- | --- | --- |
| SEED-TUNE-13 | 关系表/Mongo 局部试切 DynamoDB：限于访问模式可枚举、无复杂 ad-hoc JOIN/聚合的场景，按需定单表或多表 | DynamoDB / RDS / Aurora / DocumentDB | H5 替换 / 数据层 |
| SEED-TUNE-14 | 试切 DynamoDB 须守硬红线：单项 ≤400 KB（大对象放 S3）、禁生产 Scan/Filter 当查询、高基数 PK 防热分区 | DynamoDB / S3 | H5 替换 / 数据层 |
| SEED-TUNE-15 | DynamoDB 索引与一致性权衡：GSI 最终一致且写放大，用最小投影/稀疏索引/Overloading；强一致读成本翻倍 | DynamoDB | H5 替换 / 数据层 |
| SEED-TUNE-16 | DynamoDB 容量模式：突发/低流量/新迁选 On-Demand（注意 Warm Throughput），稳态高吞吐切 Provisioned + Auto Scaling | DynamoDB | H5 替换 / 数据层 |
| SEED-TUNE-17 | DynamoDB 事务与并发边界：TransactWrite 限 100 items / 4 MB 且耗 2× 容量，常规并发优先条件写与乐观锁 | DynamoDB | H5 替换 / 数据层 |
| SEED-TUNE-18 | DynamoDB 热点读加速（DAX）仅用于微秒级读多写少且容忍最终一致的场景，慎防小时固定成本抬高 `F_n` | DynamoDB / DAX | H5 替换 / 数据层 |
| SEED-TUNE-19 | 需完整 PostgreSQL/MySQL 能力但峰谷悬殊的关系负载可试切 Aurora Serverless v2，须权衡 ACU 扩缩滞后 | Aurora Serverless v2 / Aurora / RDS | H5 替换 / 数据层 |
| SEED-TUNE-20 | 无 C5 扩展/存储过程/触发器约束且需空闲缩零的 PostgreSQL 负载可试切 Aurora DSQL，须适配 OCC 重试与 3,000 行事务上限 | Aurora DSQL / Aurora PostgreSQL | H5 替换 / 数据层 |

---

## 二、第一部分：D-local 局部性能与成本调优

### SEED-TUNE-01
- **维度标签**：`D-local调优`、`配置级`、`计算形态`
- **服务标签**：`Lambda Event Functions`
- **情境**：`Lambda Event Functions` 初版上线后（C 阶段默认内存档位）出现执行耗时偏高、CPU 受限或单位请求成本未达最优。
- **倾向**：通过 `AWS Lambda Power Tuning`（主动压测扫档）或 `AWS Compute Optimizer`（基于历史指标）联合评估不同内存档位下的延迟与成本，而非凭经验保留 128 MB 默认值或仅按 `Max Memory Used` 贴边压缩内存。
- **理由**：Event Functions 的 vCPU 与网络带宽严格随内存同比分配（1,769 MB ≈ 1 vCPU）；对 CPU 密集或初始化偏重的函数，提高内存往往能成比例缩短 Duration，使总 GB-s 费用持平甚至更低，同时显著改善 p99 延迟。
- **出处**：`merged v2` §7 COST06-BP02（L4386）、§8 PERF02-BP03（L5109、L5123）、§8 Serverless Lens AWS Lambda（L5257、L5294）、§8 Serverless Lens Lambda cost and performance optimization（L5301–5305）、附录 A4（L12141–12150）；`lambda-dg-kb/02-design-playbook.md` §8（L164）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §6（L92–99）；`wellarchitected-serverless-lens/08-design-playbook.md` §8–9（L214、L223）。

- **实测校准注记**：跨应用实测校准（O6, 3 apps）：内存/vCPU 寻优存在明确双边界与失效区——(1) 下界：避免仅按 Max Memory Used 向下压至 <512 MB，CPU/TLS 签名受限函数会反向恶化延迟与总成本；(2) 上界：单线程 CPU 爆发（如密码哈希/大对象序列化）精准止步于 ~1,792 MB（1 整核 vCPU），超过后 GB-s 线性白涨、零收益；(3) 失效区：下游 I/O 往返、大载荷传输（~500 KB+，约 1,024 MB 即触顶）及庞大文件树运行时 Init（文件 I/O 受限）均不随升内存改善。统一以与客户端噪声无关的『每调用 GB-ms + Billed Duration p99』作为停手判据。
### SEED-TUNE-02
- **维度标签**：`D-local调优`、`配置级`、`计算形态`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：计算组件的运行时与第三方依赖不强绑定 x86 专用指令集（如 AVX2 或仅 x86 编译的闭源二进制），希望在架构不变的前提下同时压降计算成本与提升性价比。
- **倾向**：优先将 `Lambda Event Functions`、`ECS Fargate` 与 `EC2` 切换为 **Arm64（AWS Graviton）** 处理器（`Lambda Web Functions` 默认即 Arm64）；切换后须在代表负载下做 x86 vs Arm64 实测对比（Lambda 可用版本 Alias 按比例分流比对 Duration 与延迟），而非盲切。
- **理由**：Graviton 在通用、计算密集与内存密集负载上通常具备更优的性价比与更低单价；但部分依赖原生 C/C++ 库或特定 SIMD 指令（如 AVX2）的工作负载在 x86 与 Arm64 间表现存在差异，必须用实测验证无性能回退。
- **出处**：`merged v2` §7 COST06-BP02（L4386）、§8 Serverless Lens Lambda cost and performance optimization（L5307）、§8 Choosing an AWS compute service（L5663–5665）、附录 A4（L12151）；`lambda-dg-kb/02-design-playbook.md` §8（L164）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §6（L97–99）；`wellarchitected-serverless-lens/08-design-playbook.md` §9（L223）。

### SEED-TUNE-03
- **维度标签**：`D-local调优`、`代码级`、`拆分粒度`
- **服务标签**：`Lambda Event Functions`
- **情境**：Q3.6 组件级归因显示 `Init Duration` 偏高、突发或低负载期冷启动拖累 p99 尾延迟与计费时长（INIT 阶段会计费）。
- **倾向**：严格按“先免费代码瘦身、后配置调优、最后才考虑付费预热”的顺序治理冷启动：优先裁剪部署包体与 Layer、仅 import 实际执行的子模块、拆分包含多条无关路径的肥函数、移除非必要 Lambda Extensions；不要在未做包体瘦身前直接花钱上 Provisioned Concurrency。
- **理由**：冷启动耗时直接受包体下载/解压、静态依赖加载和运行时初始化影响；且 Lambda Extensions 与函数共享 CPU、内存与存储，并计入部署包上限和 Init 耗时，冗余的监控/安全扩展会显著放大冷启动与执行开销。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5261、L5266、L5274）；`lambda-dg-kb/02-design-playbook.md` §8（L165）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §4（L60–69）、§7（L101–105）；`wellarchitected-serverless-lens/08-design-playbook.md` §8（L214）。

- **实测校准注记**：跨应用实测校准（O6, 3 apps）：冷启动归因须先区分 Init Duration 与首请求 Duration——若 Init 很短而冷请求 Duration 极大，根因通常是框架/SDK/DB 客户端的惰性 require/import 落在了 handler 内而非包体体积，将其提升至 module scope 是零固定费优先杠杆，可同时压降冷请求耗时、冷启触发数与 billed GB-s；若 Init 本身因庞大依赖文件树而偏高，属平台文件 I/O 受限，升内存基本无效，须通过剪包剔除死重文件或拆分路径治理。
### SEED-TUNE-04
- **维度标签**：`D-local调优`、`代码级`、`数据层`
- **服务标签**：`Lambda Event Functions`
- **情境**：函数在热调用期间仍频繁出现 TLS 握手、SDK 客户端构造、数据库连接新建或重复拉取静态配置/素材带来的额外延迟与 CPU 消耗。
- **倾向**：将 AWS SDK 客户端、数据库连接、配置/密钥读取等昂贵一次性初始化移至 handler 外部（全局作用域），并将只读静态资产或模型缓存于 `/tmp` 目录；同时为 HTTP/SDK 连接显式启用运行时对应的 `keep-alive` 指令，并在复用连接前校活；严禁在全局内存或 `/tmp` 中缓存跨调用的用户私有数据或安全敏感状态。
- **理由**：Lambda 会在调用后保留执行环境一段时间供后续调用复用，全局复用与 keep-alive 可显著缩短热调用 Duration 并降低成本（Lambda 会清理长时间空闲连接，不配 keep-alive 易触发连接错误）；但执行环境生命周期不可控且可能复用，不能当作持久化或用户隔离存储。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5282）、§8 Serverless Lens Code optimization（L5313）、附录 A4（L12107–12111）；`lambda-dg-kb/02-design-playbook.md` §5.2（L137–138）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §4（L66）；`wellarchitected-serverless-lens/08-design-playbook.md` §8–9（L214、L229）。

- **实测校准注记**：跨应用实测校准（O6, 3 apps）：将冷/热路径上相互独立的多波串行查询改为单波并发，可免费缩短冷槽占用并直接削减冷启动数量；但须守三条硬护栏——(1) 严禁将带写入/建模型副作用的探针（如缺失即建）与只读查询并行，防静默空结果竞态；(2) 低 vCPU 份额（≤512 MB）下严禁用后台线程做 TLS/连接预热，会抢占主线程 CPU 造成净亏损；(3) 任何热路径精简发运后必须回读线上 Environment.Variables 与下游消息发送计数，防止静默跳过异步边造出虚假 p99 收益。
### SEED-TUNE-05
- **维度标签**：`D-local调优`、`配置级`、`计算形态`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：完成包体瘦身与内存调优后，关键同步 API 的冷启动仍导致突发期或低负载期 p99 击穿相对 SLO。
- **倾向**：
  - 若函数为 **Java 11+ / Python 3.12+ / .NET 8+** 的 Event Function 且不使用 EFS、S3 Files 或 `>512 MB` `/tmp`，优先评估 **Lambda SnapStart**（发布版本/Alias 生效，须在 `afterRestore` hook 中重建网络连接并刷新随机数/唯一 ID）；
  - 若为 **Node.js / Ruby** 等不支持 SnapStart 的运行时，或必须彻底消除扩容抖动，仅对关键同步路径配置 **Provisioned Concurrency（PC）** 并结合 Application Auto Scaling（按计划或利用率）动态伸缩，切忌全量函数普开 PC；注意 `Lambda Web Functions` 无最小/预留环境配置，且 SnapStart 与 PC 互斥。
- **理由**：SnapStart 通过 Firecracker 内存/磁盘快照实现亚秒级恢复（按快照缓存与恢复计费），无需像 PC 一样为常驻预初始化环境支付持续固定费用；PC 会直接抬高改版固定成本 `F_n`，若配置远高于峰值或未监控 spillover/利用率，极易抹平 Serverless 在低谷期的成本优势。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5243、L5249、L5296）、附录 A4（L12172）；`lambda-dg-kb/02-design-playbook.md` §8（L166–167）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §2.2（L37–42）、§5（L71–88）；`wellarchitected-serverless-lens/08-design-playbook.md` §8（L214）。
- **被取代的旧出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5243、L5296，2022 年版仅列出 Provisioned Concurrency 作为冷启动消除手段——已被 2026-11-27 Lambda Developer Guide 补齐支持 Java 11+ / Python 3.12+ / .NET 8+ 的 SnapStart 路径；Node.js 仍仅能依赖轻量化或 PC）。

- **实测校准注记**：跨应用实测校准（O6, 3 apps，Zero-PC First 纪律）：(1) 严格排在零固定费冷路径重构（module scope 预加载、并发冷 I/O、剪包）与单核内 CPU 调优之后；当 Warm p99 已达标、仅剩稀疏冷启违约时默认不买 PC；(2) 若确需局部启用 PC，仅限于到达率 ≤ ~5 rps 的低频同步腿，且副本数须按瞬时峰值冷槽公式（replicas >= arrival_rate × cold_service_time）而非均值并发（λ × p50）估算，高于 ~5 rps 的扩容腿买少量副本既挡不住冷浪又白烧空转费；(3) 新增 PC 固定费须严守占空比红线（突发场景 ≤12% F_m）与物理硬顶（< F_m），防止抹平低载/突发成本拐点。
### SEED-TUNE-06
- **维度标签**：`D-local调优`、`配置级`、`交互方式`
- **服务标签**：`Lambda Event Functions`
- **情境**：压测发现函数在下游抖动时被过早中断、异常挂起时长时间空转烧钱，或突发流量下 Lambda 高速扩容（每 10 秒 1,000 环境）击穿下游单实例数据库/外部接口并引发级联超时。
- **倾向**：基于压测数据将函数 Timeout 设为**略高于正常执行耗时并留出下游瞬态抖动余量**（同时对齐上游 API Gateway 29s/30s 等调用方超时）；当下游吞吐受限时，仅为受保护链路或关键函数配置 **Reserved Concurrency**（既作并发上限保护下游，也可设 0 作紧急熔断），切忌给所有函数都设 Reserved Concurrency 导致账号并发池（默认 1,000，最多预留 900）被切碎而引发大面积 429 限流。
- **理由**：Timeout 过大在代码死锁或下游假死时会长期占用并发并产生高额费用；Timeout 贴死正常均值则在瞬态抖动时直接失败；Reserved Concurrency 无额外费用但直接从账号并发池扣减，须配合 `ConcurrentExecutions` 与 `ClaimedAccountConcurrency` 监控调优。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5257–5259）、附录 A4（L12115、L12153、L12168–12171）；`lambda-dg-kb/02-design-playbook.md` §7（L156、L159）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §2（L25–35）；`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` §1–3（L10–35、L46–56）。

- **实测校准注记**：跨应用实测校准（O6, 2 apps）：Reserved Concurrency 并发上限仅适用于异步事件源消费者（SQS/EventBridge 队列可缓冲超限调用）；严禁用于同步 ALB/API Gateway Lambda 目标作为控冷启动手段——并发打满时 Lambda 返回 Throttling，ALB 将其渲染为 HTTPCode_ELB_5XX 而 Lambda Errors 与 Target_5XX 均为 0，极易造成隐蔽同步故障。
### SEED-TUNE-07
- **维度标签**：`D-local调优`、`配置级`、`交互方式`
- **服务标签**：`SQS`、`Lambda Event Functions`、`DynamoDB Streams`
- **情境**：通过事件源映射（ESM）消费 SQS 队列或数据流时，出现高频单条调用导致 Lambda 请求数与调用开销偏高、单条毒丸消息拖垮整批重试、或消费超时引发重复处理。
- **倾向**：通过压测调大 `BatchSize` 并配置 `Batching Window`（0–300 秒，受 6 MB 批量载荷上限约束）以摊薄单次调用开销；开启 **Partial Batch Response**（返回 `batchItemFailures`）仅重试失败记录；利用 **ESM Event Filtering**（每映射最多 5 个过滤规则，DocumentDB 除外）在调用前丢弃无关事件；对 SQS 强制保证队列 **Visibility Timeout ≥ 6× 函数 Timeout + Batching Window**，并确保消费者幂等与配置 DLQ。
- **理由**：默认收到 1 条消息即立刻触发函数，小批量会放大调用次数与启动开销；未开 Partial Batch 时单条失败会导致整批重跑；SQS Visibility Timeout 过短会使仍在处理中的消息重新可见，造成重复消费与成本浪费。
- **出处**：`merged v2` 附录 A4（L12161–12163、L12194–12201）；`lambda-dg-kb/02-design-playbook.md` §3.1–3.2（L78–80、L94–95）；`lambda-dg-kb/05-invocation-event-sources-and-integration.md` §4.2（L66–72）、§7.2（L134–137）。

### SEED-TUNE-08
- **维度标签**：`D-local调优`、`配置级`、`数据层`
- **服务标签**：`RDS`、`Aurora`、`RDS Proxy`、`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`
- **情境**：在 H5 方案 A（沿用托管关系库）下，高并发 Lambda 访问 VPC 内 RDS/Aurora 出现连接数打满、建连延迟抖动；或在低负载/常驻计算场景下，RDS Proxy 的固定小时成本显著抬高改版 `F_n`。
- **倾向**：当多并发 `Lambda Event Functions` 通过 SQL 访问关系库且实测连接数逼近实例上限或突发建连成为瓶颈时，启用 **Amazon RDS Proxy** 做托管连接池复用（同时关闭 RDS 公网可访问选项，避免 VPC 内走公网 DNS 解析）；反之，若仅低并发访问（如 L0–L2）或数据库访问集中在常驻多并发的 `ECS Fargate` / `EC2` / `Lambda Web Functions`（进程内自带连接池），应实测评估关闭 RDS Proxy 以削减 `F_n` 固定开销。
- **理由**：关系型数据库连接槽有限，Event Functions 每并发请求对应独立环境，高并发下不经连接池极易耗尽连接并触发排队/报错；但 RDS Proxy 属于按小时计费的常驻固定件，在连接数未成瓶颈时会拉高无流量/低流量区间的成本拐点。
- **出处**：`merged v2` §8 Serverless Lens AWS Lambda（L5255、L5284）、§8 Serverless Lens Code optimization（L5313）、§9 PERF03-BP02（L7867、L7878）；`lambda-dg-kb/02-design-playbook.md` §5.2（L140）；`wellarchitected-serverless-lens/08-design-playbook.md` §4.2（L149）、§8–9（L214、L229）。

### SEED-TUNE-09
- **维度标签**：`D-local调优`、`中间件级`、`数据层`
- **服务标签**：`ElastiCache`、`API Gateway`、`Lambda Event Functions`、`ECS Fargate / Express Mode`
- **情境**：Q3.6 归因显示托管数据库 CPU/IOPS 或重复只读接口耗时成为主要瓶颈，且对应热点数据的读远大于写、业务可容忍一定程度的短暂陈旧（符合 H3 功能等价）。
- **倾向**：按延迟与一致性权衡引入热点只读缓存——跨实例一致共享用远端缓存（如 `ElastiCache` Serverless/节点集群或 `API Gateway` 响应缓存），极热点低变更数据可辅以进程内/执行环境本地缓存构成多级缓存；配置合理的 TTL 或事件失效策略，**以 ≥ 80% 缓存命中率为健康基线**，并按数据变化维度（而非调用者/账号 ID）设计共享缓存键；切忌缓存频繁变更的数据或将缓存当作持久存储。
- **理由**：对低命中率或高频写数据加缓存不仅无法减轻主库压力，反而引入额外网络跳数、序列化与固定/按量缓存成本；缓存键混入无关调用者标识会制造大量重复副本并击穿命中率。
- **出处**：`merged v2` §9 PERF03-BP05（L7968–8007）、§9 Choosing an AWS database service（L8155、L8218）、§10 Serverless Lens API Gateway（L9305）；`wellarchitected-serverless-lens/08-design-playbook.md` §8（L218）。

### SEED-TUNE-10
- **维度标签**：`D-local调优`、`代码与库级`、`数据层`
- **服务标签**：`RDS`、`Aurora`
- **情境**：主库引擎与档位保持不变（Q1.7），但压测中数据库查询 p99 恶化、出现慢查询、锁争用或全表扫描，导致应用端延迟上升。
- **倾向**：先利用 `RDS Performance Insights / Database Insights` 与 SQL 执行计划（`EXPLAIN`）定位最耗时的热点查询：为高频过滤/排序列补充精准索引、删除无人使用却拖慢写入的冗余索引、改写宽查询仅 `SELECT` 所需列、对高频读低频写聚合评估物化视图，并保持表统计信息与 vacuum/reindex 健康；不要在未排查查询计划前盲目通过换大数据库实例掩盖慢 SQL。
- **理由**：缺失索引、宽查询与过期统计信息会随数据量增长迅速恶化为全表扫描和 I/O 瓶颈；而过度建索引则会增加写放大与维护开销，必须在读收益与写代价间做数据驱动权衡。
- **出处**：`merged v2` §9 PERF03-BP03（L7908、L7912）、§9 PERF03-BP04（L7934–7936、L7946–7964）。

### SEED-TUNE-11
- **维度标签**：`D-local调优`、`配置与集成级`、`被路由的方式`
- **服务标签**：`API Gateway`、`SNS`、`Lambda Event Functions`、`ALB`
- **情境**：在单 Region 压测（H1）下，API 入口层存在额外传输延迟、大 JSON 响应带宽开销，或存在仅做简单转发/过滤、不含业务逻辑的“胶水 Lambda”。
- **倾向**：
  - `API Gateway` 一律选用 **Regional 端点**（默认启用 HTTP/2 且免除额外 CloudFront 跳数，符合 H1）；若无需 REST API 专属特性（缓存/请求校验/WAF 等），优先更轻廉的 **HTTP API**；对较大文本/JSON 响应在 API Gateway 开启 **Content Encoding（响应压缩）** 并设定最小压缩阈值（默认关闭）；
  - 对不含自定义业务逻辑的透传链路，用 **API Gateway Service Proxy / Private Integration**（HTTP API 支持 ALB/NLB，REST API 支持 NLB）直接对接后端，或在扇出链路启用 **SNS 消息属性过滤**，消除无谓的中间 Lambda 调用与跳数。
- **理由**：Regional 端点在同 Region 访问下延迟最低；压缩减少传输字节与等待时间；直接集成与 SNS 过滤同时砍掉冗余 Lambda 调用费用与冷启动/序列化延迟（但若需复杂报文映射模板，须权衡 VTL 调试复杂度）。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L608–609、L617）、§10 Serverless Lens API Gateway（L9291–9307）、§10 Serverless Lens Direct integrations（L9330、L9337、L9344、L9351、L9358、L9365）；`wellarchitected-serverless-lens/08-design-playbook.md` §8–9（L213、L218、L228）。

### SEED-TUNE-12
- **维度标签**：`D-local调优`、`网络配置级`、`数据层`
- **服务标签**：`VPC`、`NAT Gateway`、`VPC Endpoint`、`S3`、`DynamoDB`、`Lambda Event Functions`
- **情境**：改版架构因组件接入 VPC 而产生意料之外的 NAT Gateway 小时费/流量处理费或跨 AZ 数据传输费，拉高 `F_n` 与可变成本。
- **倾向**：
  - 严格落实 H1 单主 AZ 集中放置，将互相高频通信的计算、数据库与 NAT 放在同一 AZ 内走私网 IP，避免双向跨 AZ 流量费；
  - 私有子网访问 `S3` 或 `DynamoDB` **必须配置免费的 Gateway VPC Endpoint**；
  - 若私有子网内 Lambda 仅需调用少量 AWS 托管服务 API（如 SQS/SNS/Secrets Manager）而无需访问公网，用 **Interface VPC Endpoint（PrivateLink）** 替代 NAT Gateway；反之若调用大量不同 AWS 服务，须按“每个 Interface Endpoint 小时费+流量费 vs 单主 AZ NAT Gateway 小时费+流量费”实算取低，绝不盲建无用 NAT 或多余 Endpoint。
- **理由**：同 AZ 私网流量通常免费，而跨 AZ 双向计费；NAT Gateway 与 Interface Endpoint 均含按小时固定费与按 GB 处理费，唯有 S3/DynamoDB 的 Gateway Endpoint 完全免费。
- **出处**：`merged v2` §10 Serverless Lens Leverage VPC endpoints（L9310–9316）、§10 COST04-BP01（L9413、L9417）、§10 COST04-BP03（L9495、L9505–9507）；`wellarchitected-serverless-lens/08-design-playbook.md` §9（L225）。

---

## 三、第二部分：D-arch 数据层架构替换（H5）

### SEED-TUNE-13
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`、`RDS`、`Aurora`、`DocumentDB`
- **情境**：B2 预标注的候选表或独立微服务在方案 A 下受困于关系库/DocumentDB 的固定实例成本 `F_n`、连接数瓶颈或高突发扩展受限，准备按 H5 局部试切 `Amazon DynamoDB`。
- **倾向**：仅当目标表/服务的**全部读写访问模式可预先完整枚举**、以主键/复合键点查或范围查为主、**不需要复杂 ad-hoc JOIN、跨表任意 WHERE 或复杂聚合分析**时，才试切 DynamoDB（如会话、购物车、设备状态、单实体明细、简单订单/目录）；迁移时必须按访问模式重新做反规范化设计，切忌 1:1 照搬关系模型；“单表设计 vs 多表设计”应按是否需一次 Query 联动多实体与团队边界决定，不必为单表而单表。
- **理由**：DynamoDB 是完全无连接池、按量可缩至零且任意规模个位数毫秒响应的 Query-driven 键值/文档库；一旦存在不可预知的多维筛选或复杂关联查询，强迁 DynamoDB 会退化为全表 Scan 或索引失控，反而在延迟与成本上劣于关系库/DocumentDB。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L632）、§9 PERF03-BP01（L7822、L7826）、§9 Choosing an AWS database service（L8080、L8196、L8212–8213、L8232–8234）；`dynamodb-dg-kb/02-data-modeling.md` §1（L9–25）、§3.1（L49–51）、§6（L124–135）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §2（L49）、§3（L55）、§4（L70、L82）；`wellarchitected-serverless-lens/08-design-playbook.md` §4.2（L145、L149）。

### SEED-TUNE-14
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`、`S3`
- **情境**：将关系表或 MongoDB 集合重建模到 DynamoDB 时，面临记录体较大、键值分布不均或列表筛选查询等典型迁移陷阱。
- **倾向**：严格守住四条建模硬红线——
  1. **单项 ≤ 400 KB**：大 JSON、大数组、图片/文件本体绝不塞入 DynamoDB，改存 `S3` 并在表中仅保留对象 key/元数据，或将大列表拆分为多条 item；
  2. **禁止生产 Scan 与 Filter 当查询**：所有在线查询必须落到表或 GSI 的 Partition Key（辅以 Sort Key 范围/前缀），`FilterExpression` 仅在读后过滤、不省读容量；
  3. **高基数均匀 Partition Key**：严禁用低基数字段（如 `status`）或裸日期/时间戳作 PK，防热分区限流（时间序列用实体+时间桶 PK 并配 TTL，热点计数用分片计数）；
  4. **控制 Item Collection 规模**：避免同一 PK 下无限增长，必要时分片、拆表或启用 TTL 清理。
- **理由**：400 KB 是不可突破的硬上限；Scan 成本与延迟随表体积线性恶化；热分区会直接触发 `ThrottlingException`，Adaptive Capacity 只能缓解而不能替代合理的 Key 设计。
- **出处**：`merged v2` §9 PERF03-BP02（L7865、L7876）；`dynamodb-dg-kb/02-data-modeling.md` §2（L32–33）、§5.2（L98–101）、§5.4（L112–114）、§7（L139–147）；`dynamodb-dg-kb/03-reads-writes-consistency-transactions.md` §3（L41）、§4（L48–52）；`dynamodb-dg-kb/04-capacity-and-scaling.md` §6（L56–58）；`dynamodb-dg-kb/06-performance-cost-and-dax.md` §1–3（L9–44）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §4（L71–77、L80）。

### SEED-TUNE-15
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`
- **情境**：迁移后的 DynamoDB 表需要支持除主查询外的多种查询维度，或业务对部分读取有强一致性要求。
- **倾向**：
  - 优先用主表 PK/SK 承接核心查询，次要查询再建 **GSI**，避免“每个查询单独建一个 GSI”，积极利用 **GSI Overloading**（前缀复用）与 **稀疏索引**（仅对符合状态的项写索引键），且 GSI 投影优先 `KEYS_ONLY` 或最小 `INCLUDE` 而非 `ALL`；
  - 严格区分一致性：**GSI 仅支持最终一致**，若业务要求按非主排序键强一致读取，只能评估建表时创建的 **LSI**（同 PK、共享表容量、默认上限 5 个）或回到主表/应用层版本号校验；常规容忍短暂延迟的读默认用最终一致（1 RCU = 2×4 KB），仅金额/库存/权限等关键路径开启强一致读（1 RCU = 4 KB，读成本翻倍）。
- **理由**：GSI 拥有独立存储与 WCU/RCU，每次基表写入都会产生 GSI 写放大，投影 `ALL` 或滥建 GSI 会使写入成本成倍膨胀；误把 GSI 当强一致会导致读旧数据覆盖写。
- **出处**：`dynamodb-dg-kb/02-data-modeling.md` §3.3（L60–65）、§4（L69–86）、§5.5（L118–120）；`dynamodb-dg-kb/03-reads-writes-consistency-transactions.md` §2（L24–31）；`dynamodb-dg-kb/04-capacity-and-scaling.md` §2（L24–29）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §4（L74–75、L78）。

### SEED-TUNE-16
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`
- **情境**：选定试切 DynamoDB 后，需要在 `On-demand` 与 `Provisioned` 容量模式之间抉择，以匹配不同负载形态（L0–L6 稳态与突发）下的延迟与成本表现。
- **倾向**：新迁移表、低流量/可归零或突发不可预测负载（对应间歇/突发场景）默认采用 **On-demand 模式**（按实际读写请求单位计费，免容量规划）；若目标负载长期处于高利用率稳态且吞吐可预测，可在压测摸清 RCU/WCU（计入 item 向上取整 1 KB 写/4 KB 读、GSI 与事务放大）后切换评估 **Provisioned + Auto Scaling**；同时须注意新建 On-demand 表并非瞬间无限扩容，大突发压测前须关注并按需配置 **Warm Throughput** 预热。
- **理由**：On-demand 在低谷期无固定容量费用，是多数 Serverless 场景的推荐起点；但高稳态下 Provisioned 单位成本更低；忽略 Warm Throughput 会在突发压测初期引发非预期的限流抖动。
- **出处**：`merged v2` §9 Serverless Lens DynamoDB on-demand and provisioned capacity（L8010–8022）；`dynamodb-dg-kb/04-capacity-and-scaling.md` §1–5（L9–52）、§7（L62–68）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §3（L59）、§5（L93）；`wellarchitected-serverless-lens/08-design-playbook.md` §4.2（L145）、§8–9（L216、L226）。

- **实测校准注记**：跨应用实测校准（O6, 2 apps）：(1) 在 DynamoDB On-Demand（PAY_PER_REQUEST）模式下，删除冗余 KEYS_ONLY GSI 作为降本手段前，须先核算 item + 索引项总字节是否跨越 1 KB WRU 取整边界——不跨界时索引写入不增 WRU（『多 1 个二级索引 = 多 1 WCU』仅适用 Provisioned 模式）；(2) 数据层切 On-Demand 虽可归零 DB 固定费，但若计算层叠加常驻 PC/容器或保留常开主库，全栈仍无法兑现低占空比突发形态的月拐点 N*。
### SEED-TUNE-17
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`
- **情境**：待替换的业务模块包含并发读-改-写或跨多条记录/多表的原子事务需求（如订单+库存+支付状态同步更新）。
- **倾向**：单条记录并发更新优先使用 **条件写（`ConditionExpression`）+ 乐观锁版本号**，禁止无条件读-改-写或直接 `PutItem` 覆盖；跨项/跨表强原子性可使用 `TransactWriteItems`（配 `ClientRequestToken` 保幂等并解析 `CancellationReasons`），但若单事务需修改 **超过 100 个 item、总大小超 4 MB**，或存在高冲突长事务/大批量原子写，应判定不适合直接迁入 DynamoDB（须改用 Saga 补偿或留在关系库）。
- **理由**：`TransactWriteItems` 具有 100 items / 4 MB 硬上限，且消耗 **2× WCU/RCU**，高冲突热点下取消率高、延迟与成本显著上升。
- **出处**：`dynamodb-dg-kb/02-data-modeling.md` §6（L129）；`dynamodb-dg-kb/03-reads-writes-consistency-transactions.md` §3（L42–44）、§6.1（L65–77）；`dynamodb-dg-kb/04-capacity-and-scaling.md` §2（L27）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §4（L79、L81）。

### SEED-TUNE-18
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`DynamoDB`、`DAX`
- **情境**：试切 DynamoDB 后，核心只读路径出现热点 key 压力或需要从个位数毫秒进一步压缩至微秒级读延迟。
- **倾向**：仅当负载呈现**极高读占比、重复热点读、要求微秒级读延迟且可接受最终一致**时，才评估引入 **DynamoDB Accelerator（DAX）**（写透缓存、API 兼容）；对于写密集、强一致读或低流量场景，明确**不要**引入 DAX。
- **理由**：DAX 属于部署在 VPC 内、按集群节点小时持续计费的常驻资源，会显著抬高改版固定成本 `F_n`；且 DAX 仅提供最终一致读，在写多或低命中率场景下不仅无性能收益，还会大幅恶化单位成本。
- **出处**：`merged v2` §10 Serverless Lens API Gateway（L9305）；`dynamodb-dg-kb/06-performance-cost-and-dax.md` §5（L62–67）、§7（L91、L96–97）；`dynamodb-dg-kb/09-design-playbook-and-index.md` §3（L64）、§4（L84）；`wellarchitected-serverless-lens/08-design-playbook.md` §4.2（L145）、§8（L216）。

### SEED-TUNE-19
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`Aurora Serverless v2`、`Aurora`、`RDS`
- **情境**：应用必须保留完整 PostgreSQL 或 MySQL 兼容能力（含复杂 JOIN、存储过程、触发器或 `pgvector`/`PostGIS` 等扩展，无法迁 DynamoDB 或 DSQL），但在 L0–L2 低谷期或间歇突发场景下，方案 A 的固定规格托管库固定成本 `F_n` 偏高。
- **倾向**：在 D-arch 中对低谷/峰谷悬殊场景试切 **Amazon Aurora Serverless v2**（注意 Aurora Serverless v1 已于 2025-03-31 停止服务，绝不选用），通过按负载自动扩缩 ACU（计算与存储自动伸缩）压降闲时固定成本；但压测时必须重点核验 **ACU 突发爬坡滞后与缩容回暖期的 p99 延迟抖动**，且在持续稳态高负载（L4–L6）下须与固定规格实例做真实账单对比，不满足相对 SLO 或稳态更贵则回退方案 A。
- **理由**：Aurora Serverless v2 属于“Serverless Capacity”模型，免改业务 SQL 即可在高度波动负载下自动缩容省钱；但 ACU 动态扩缩存在响应延迟，这也是 A3/Q1.7 基线默认先用固定规格实例、将 Aurora Serverless v2 留到 D-arch 做消融对照的根本原因。
- **出处**：`merged v2` §1 Choosing an AWS serverless service（L634、L930）、§9 Choosing an AWS database service（L8081、L8084、L8140、L8206）。
- **被取代的旧出处**：`merged v2` §9 Choosing an AWS database service（L8084 注明 `Amazon Aurora Serverless v1` 已于 2025-03-31 到达生命周期终点 EOL，不再作为候选）。

### SEED-TUNE-20
- **维度标签**：`D-arch数据层替换`、`数据层`
- **服务标签**：`Aurora DSQL`、`Aurora PostgreSQL`
- **情境**：PostgreSQL 单体服务在无流量期希望数据库真正**缩容至零且免实例运维**（“Serverless Operations”），或需要突破单实例写入上限，同时仍希望保留关系模型、外键、JOIN 与视图。
- **倾向**：先过 **C5 兼容性硬门**——仅当目标库**不依赖** PostgreSQL 扩展（如 `pgvector`、`PostGIS`、`pg_trgm`）、存储过程（`CREATE PROCEDURE`）、过程语言函数（`CREATE FUNCTION` 仅支持 SQL 语言）、触发器、单集群多数据库、临时表或非 `C` 排序规则时，才可在 D-arch 试切 **Amazon Aurora DSQL**；试切时还须改造应用适配三项行为差异：① **乐观并发控制（OCC）**冲突在提交时返回序列化错误（而非行锁等待），应用必须实现重试逻辑；② 事务隔离级别固定为 **Repeatable Read**；③ 单事务最多修改 **3,000 行**，大批量写须拆分小事务（主键推荐 UUID，自增序列需设缓存 1 或 ≥65,536）。
- **理由**：Aurora DSQL 无需配置 VPC 或管理实例、空闲可缩容至零并自动扩展计算/I/O/存储，能显著削减间歇负载下的数据库固定成本 `F_n`；但其 SQL 特性面和并发/事务语义与标准 Aurora PostgreSQL 存在硬性差异，带扩展或重锁竞争的既有单体强切会导致功能失败或重试风暴。
- **出处**：`merged v2` §9 Choosing an AWS database service（L8080、L8094、L8141–8148、L8194–8195、L8207）。

---

## 四、来源冲突与文档空白说明

### 1. 本次整合处理的来源演进与冲突
1. **Lambda 冷启动消除方案（`SEED-TUNE-05`）**
   - **采用（新）**：2026-11-27 `Lambda Developer Guide`（`lambda-dg-kb/06-scaling-concurrency-and-cold-start.md` L71–88）——SnapStart 已扩展支持 Java 11+ / Python 3.12+ / .NET 8+，成为比付费 Provisioned Concurrency 更低固定成本的优先选项（Node.js 仍不支持，且与 PC/EFS/>512 MB `/tmp` 互斥）。
   - **被取代（旧）**：2022 `Serverless Applications Lens`（`merged v2` §8 L5243、L5296）——仅将 Provisioned Concurrency 列为冷启动消除机制。
2. **Aurora Serverless 版本演进（`SEED-TUNE-19`）**
   - **采用（新）**：2026-11-24 `Choosing an AWS database service`（`merged v2` §9 L8081、L8084）——明确 Aurora Serverless v1 已于 2025-03-31 EOL，仅以 **Aurora Serverless v2**（Serverless Capacity）与 **Aurora DSQL**（Serverless Operations）作为候选。
3. **DynamoDB On-Demand 突发预热认知（`SEED-TUNE-16`）**
   - 2026-11-27 `DynamoDB Developer Guide`（`dynamodb-dg-kb/04-capacity-and-scaling.md` L34、L48–52）补充 **Warm Throughput** 机制，修正了“On-Demand 无需任何预热即可瞬间扛任意突发”的常见误解。
4. **S3 Select 历史建议（未纳入主推）**
   - 2022 `Serverless Applications Lens`（`merged v2` §8 L5331–5337）曾推荐 S3 Select 减少 Lambda 下载大对象体积；因该特性已非当前主流通用建议，本种子在 `SEED-TUNE-10` 聚焦关系库查询计划与索引优化，不将 S3 Select 列为通用调优先验。

### 2. 本地文档依据薄弱点（待实测与 O6 台账补齐）
1. **RDS Proxy 固定成本 vs 并发拐点（`SEED-TUNE-08`）**：本地文档定性指出高并发 Lambda 须配 RDS Proxy，但缺少 On-Demand 口径（H8）下“低并发何时关闭 RDS Proxy 更省钱、何时不配会击穿连接池”的实测拐点。
2. **Aurora Serverless v2 ACU 扩缩滞后量化（`SEED-TUNE-19`）**：本地文档仅定性说明适用于高度波动负载，缺少突发波形下（如 L2 → 1.5× `R_max`）ACU 爬坡延迟对 p99 相对 SLO 的实测影响数据，需在 D-arch 实测并沉淀入 O6 Case Note。
3. **Aurora DSQL 与方案 A 的单 Region 成本/延迟对比（`SEED-TUNE-20`）**：`merged v2` 详细列出了 DSQL 的 SQL/OCC/3,000 行兼容边界，但缺少单 Region 下 DSQL（DPU 计费）与固定规格 Aurora PostgreSQL / Aurora Serverless v2 的成本拐点与 OCC 冲突重试开销实测数据。
4. **ALB 细节调优（`SEED-TUNE-11`）**：本地资料对 API Gateway（Regional/HTTP/2/压缩/直接集成）调优覆盖充分，但对 ALB 目标组健康检查、HTTP/2、Keep-Alive 超时与 LCU 成本细粒度调优着墨较少，后续可按需补查 ELB 文档。
