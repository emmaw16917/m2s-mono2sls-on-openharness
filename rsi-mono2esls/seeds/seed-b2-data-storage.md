# 架构设计先验种子：B2 数据连接与存储选型（Data & Storage）

> **状态**：B 阶段基线草案（2026-12-14，对应 `hybrid-migration-pipeline-design.md` §4.2 B2 / Q4.5）
> **范围**：覆盖 B2 阶段 **数据层** 决策维度，严格遵循已确认边界（H2、H5、C1、C5、Q1.7）：
> 1. **方案 A 主库引擎选型**：关系型 `Amazon Aurora` / `Amazon RDS`（PostgreSQL / MySQL 等）、文档型 MongoDB → `Amazon DocumentDB`，受 C5 扩展/存储过程/触发器约束，且 Q1.7 要求单体与改版主方案采用同档固定规格托管库；
> 2. **连接管理与 VPC 数据通路**：Lambda 直连关系型 DB vs `Amazon RDS Proxy`（防连接风暴 vs `F_n` 固定成本）、VPC 附着与 Gateway VPC Endpoint；
> 3. **存储选型**：`Amazon S3` vs `Amazon S3 Files` vs `Amazon EFS` vs Lambda `/tmp`（Event Functions 最高 10 GB，Web Functions 仅 512 MB [C1]）vs `Amazon EBS`（仅 EC2），重点覆盖 H2 文件处理/媒体/ML 类应用（如 Immich）；
> 4. **本地/进程内状态与会话/缓存外置**：复用主库表 vs `Amazon ElastiCache` vs 轻量 `Amazon DynamoDB` 状态表；
> 5. **预标注 D-arch 候选**：给出 B2 阶段应预标入 `d_arch_candidates` 的数据层替换候选（`Amazon DynamoDB` / `Amazon Aurora Serverless v2` / `Amazon Aurora DSQL`）判据（详细建模与替换细则归 `seed-d-tuning.md`）。
> **已排除**：多 Region 复制与跨 Region 强一致、多 AZ 高可用冗余（H1/H7，主 AZ 集中放置）、存量数据迁移 / DMS / 双写（H6）、D 阶段 DynamoDB 单表/分区键详细建模与容量调优（归 `seed-d-tuning.md`）、OLAP 数据仓库（Redshift）与边缘/混合存储（Storage Gateway / Outposts）。
> **冲突处理原则**：来源冲突以最新文档为准（2026-11-27 Lambda Developer Guide > 2026-11-24 Database / Storage Decision Guides > 2022 Serverless Lens）；被取代的旧建议仅记入 `被取代的旧出处` 备查。
> **资料简称**：`merged v2` 指 `aws architecture reference (merged v2).md`；`decision-playbook` 指 `aws-decision-guides-pdf/02-design-playbook.md`；`lambda-dg-kb/...` 指同目录 `lambda-dg-kb/` 下对应文件。

---

## 一、种子条目总览（共 15 条）

| ID | 核心判断（简述） | 关联服务 | 共现维度 |
| --- | --- | --- | --- |
| SEED-DATA-01 | B 阶段方案 A 沿用原引擎族 + 同档固定规格托管库，不做数据重建模 | Aurora / RDS / DocumentDB | — |
| SEED-DATA-02 | 依赖 PostgreSQL 扩展（pgvector/PostGIS/pg_trgm）、存储过程或触发器 → 必选 Aurora/RDS PostgreSQL，硬排除 DSQL | Aurora PostgreSQL / RDS PostgreSQL / Aurora DSQL | — |
| SEED-DATA-03 | MongoDB 单体 → 方案 A 映射至 DocumentDB，须核查兼容性（可复用其原生向量索引） | DocumentDB / DynamoDB | — |
| SEED-DATA-04 | 高并发 Lambda Event Functions 访问关系型 DB → 引入 RDS Proxy 或并发限流防连接风暴，权衡 `F_n` 固定费 | RDS Proxy / RDS / Aurora / Event Functions | 计算形态 |
| SEED-DATA-05 | 低并发或仅常驻/多并发层（Fargate/EC2/Web Functions）访问 DB → 优先进程内连接池复用，免引 RDS Proxy 推高 `F_n` | RDS Proxy / RDS / Aurora / Web Functions / Fargate / EC2 | 计算形态 |
| SEED-DATA-06 | Lambda 仅在访问 VPC 私有数据时附着 VPC（控 ENI 配额）；VPC 内访 S3/DynamoDB 走免费 Gateway Endpoint 免 NAT 费 | Event Functions / Web Functions / S3 / DynamoDB / RDS / EFS | 计算形态、入口/网络边界 |
| SEED-DATA-07 | 非结构化文件、媒体上传、缩略图与批处理输入输出 → 优先 S3 对象存储，不存 DB BLOB 或本地盘 | S3 / Event Functions | 交互方式 |
| SEED-DATA-08 | 单次调用临时处理空间（媒体转码/临时解压/只读模型缓存）→ 用 `/tmp`（Event ≤ 10 GB、Web 固定 512 MB），严禁当持久态 | Event Functions / Web Functions | 计算形态 |
| SEED-DATA-09 | 多节点共享持久 POSIX 文件或超 `/tmp` 需持久化 → 文件为主库选 EFS，数据已在 S3 选 S3 Files（均须 VPC 且禁 SnapStart） | EFS / S3 Files / S3 / Event Functions / Fargate / EC2 | 计算形态 |
| SEED-DATA-10 | 低延迟高 IOPS 独占直连块存储（如 gp3 最高 64 TiB / 80,000 IOPS）→ 选 EBS，但仅限单 EC2 实例直连 | EBS / EC2 / EFS / S3 | 计算形态 |
| SEED-DATA-11 | 进程内/本地会话与共享状态 → 拆出为无状态 Lambda 或多实例 Fargate 前必须先外置，并区分持久态与可重算缓存 | RDS / Aurora / ElastiCache / DynamoDB | 计算形态、是否拆出 |
| SEED-DATA-12 | 外置会话/轻量状态存储选型：中低并发优先复用主库表或按量 DynamoDB（控 `F_n`）；亚毫秒/Redis 语义刚需才引 ElastiCache | DynamoDB / ElastiCache / RDS / Aurora | — |
| SEED-DATA-13 | 读缓存边界：仅对读远多于写、变更慢且命中率 ≥ 80% 的热点数据引缓存；禁把缓存当持久主库 | ElastiCache / API Gateway | 被路由的方式 |
| SEED-DATA-14 | 预标 D-arch（DynamoDB）：主键点查、访问模式可枚举、无复杂 JOIN/多表事务且高突发/可归零的独立表组 | DynamoDB / RDS / Aurora / DocumentDB | 拆分粒度 |
| SEED-DATA-15 | 预标 D-arch（Aurora Serverless v2 / DSQL）：高波动/长空闲关系库预标 Serverless v2；无 C5 限制且可容忍乐观锁重试者可加标 DSQL | Aurora Serverless v2 / Aurora DSQL / Aurora PostgreSQL / RDS | — |

---

## 二、数据连接与存储选型先验种子条目

### SEED-DATA-01
- **维度标签**：`数据层`
- **服务标签**：`Amazon Aurora`、`Amazon RDS`、`Amazon DocumentDB`
- **情境**：在 B 阶段为单体应用制定主方案（H5 方案 A + Q1.7），需要在“保持原引擎族并采用全托管固定规格库”“在 EC2 自管数据库”与“在 B 阶段直接重建模为 NoSQL / 无服务器自动扩缩库”之间抉择。
- **倾向**：B 阶段主方案统一采用与单体原引擎族对应的**全托管固定规格数据库**（关系型 → `Amazon Aurora` / `Amazon RDS`；MongoDB → `Amazon DocumentDB`），与 A3 单体基线保持同档配置；不在 B 阶段做跨引擎数据重建模，也不在主方案中默认启用 Aurora Serverless v2。
- **理由**：全托管数据库可消除自管实例的打补丁、备份与底层运维开销，同时通过复用现有引擎与 SQL/查询语义最小化重构风险；单体与改版使用同档固定规格托管库可隔离数据库部署与 ACU 扩缩滞后抖动的干扰，使 E 阶段能准确分离计算层迁移收益（数据层替换留给 D-arch 形成消融对照）。
- **出处**：`merged v2` §9 PERF03-BP01（L7826、L7828）、Choosing an AWS database service（L8071–8073、L8098、L8116、L8139、L8206、L8210、L8213）；`decision-playbook` §4（L107）。

### SEED-DATA-02
- **维度标签**：`数据层`
- **服务标签**：`Amazon Aurora PostgreSQL`、`Amazon RDS for PostgreSQL`、`Amazon Aurora DSQL`
- **情境**：A1 静态分析检出 PostgreSQL 单体使用了扩展（如 `pgvector`、`PostGIS`、`pg_trgm`）、存储过程（`CREATE PROCEDURE`）或过程语言函数、触发器、单集群多数据库、临时表或非 `C` 排序规则（collation），如 Immich 依赖 `pgvector` 做向量检索。
- **倾向**：必须选择 `Amazon Aurora PostgreSQL` 或 `Amazon RDS for PostgreSQL`，**硬排除** `Amazon Aurora DSQL`（且向量检索优先直接复用现有 PostgreSQL 引擎的 `pgvector` 扩展，无需额外引入独立向量数据库）。
- **理由**：Aurora DSQL 仅支持 SQL 语言函数，明确不支持 `CREATE PROCEDURE`、触发器、上述 PostgreSQL 扩展、单集群多库、临时表及非 `C` collation；而 Aurora PostgreSQL 与 RDS for PostgreSQL 均原生支持完整 PostgreSQL 特性面与 `pgvector`，可在单库内同时承载事务数据与向量检索，避免多库同步与架构膨胀。
- **出处**：`merged v2` §9 Choosing an AWS database service（L8141–8148、L8161–8162、L8175、L8195、L8206）；`decision-playbook` §4（L106–107）。

### SEED-DATA-03
- **维度标签**：`数据层`
- **服务标签**：`Amazon DocumentDB`、`Amazon DynamoDB`
- **情境**：单体原数据库为 MongoDB，存储多层嵌套的半结构化 JSON 文档，并依赖对文档内部字段的灵活查询或聚合管道。
- **倾向**：B 阶段方案 A 映射至 `Amazon DocumentDB (with MongoDB compatibility)`，并在 A1/C1 阶段核查应用所用的 MongoDB API 与操作符兼容性（若含向量检索需求可复用 DocumentDB 原生 HNSW/IVFFlat 向量索引）；若部分集合退化为纯主键点查且无复杂字段查询，仅在 B2 预标入 D-arch 的 `DynamoDB` 候选。
- **理由**：DocumentDB 专为半结构化文档与多字段丰富查询优化，提供 MongoDB 协议兼容与原生向量索引，能以最小代码改动实现托管化；但部分高级 MongoDB 特性存在兼容差异，须在实现前通过兼容性检查核实。
- **出处**：`merged v2` §9 PERF03-BP01（L7822、L7830）、Choosing an AWS database service（L8118、L8178、L8213、L8337–8340）。

### SEED-DATA-04
- **维度标签**：`数据层`、`计算形态`
- **服务标签**：`Amazon RDS Proxy`、`Amazon RDS`、`Amazon Aurora`、`Lambda Event Functions`
- **情境**：多个或高并发 `Lambda Event Functions` 需要通过 SQL 直接读写关系型数据库（RDS / Aurora），且突发流量下并发执行环境数可能快速攀升并逼近数据库最大连接数上限。
- **倾向**：优先在 Lambda 与关系型数据库之间引入 `Amazon RDS Proxy` 做托管连接池复用；若因固定小时成本（`F_n`）暂不引入 RDS Proxy，则必须配合 Lambda `reserved concurrency` 上限或队列削峰保护数据库，并在 B4 复核连接数风险。
- **理由**：关系型数据库的最大连接槽位有限，而 Event Functions 每个并发请求对应独立执行环境、各自打开数据库连接，突发扩容极易引发连接风暴导致数据库拒绝服务（看似性能问题实为连接配置问题）；RDS Proxy 在中间层池化并复用后端数据库连接，但会引入按 vCPU 计费的常驻固定成本 `F_n`，须结合预期并发与总固定件占比权衡。
- **出处**：`merged v2` §3 SL Reliability-Foundations（L1642）、§8 SL AWS Lambda（L5282、L5284）、SL Code optimization（L5313）、AWS Fargate or AWS Lambda?（L7467）、§9 PERF03-BP02（L7867、L7878）；`lambda-dg-kb/02-design-playbook.md` §5.2（L140）。

### SEED-DATA-05
- **维度标签**：`数据层`、`计算形态`
- **服务标签**：`Amazon RDS Proxy`、`Amazon RDS`、`Amazon Aurora`、`Lambda Event Functions`、`Lambda Web Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：关系型数据库仅由低并发的异步/定时 `Lambda Event Functions` 访问，或主要由常驻多并发进程（`ECS Fargate / Express Mode`、`EC2`）及单环境多并发的 `Lambda Web Functions`（默认 64 并发/环境）访问。
- **倾向**：优先采用应用层直连 + 进程内/handler 外全局作用域连接池复用 + TCP `keep-alive` 保活，**避免无条件引入 `Amazon RDS Proxy`**（将其留作 D-local 实测发现连接瓶颈时的开关调优项）。
- **理由**：常驻容器/实例与多并发 Web Functions 可在单个进程内跨大量并发请求共享连接池，大幅降低所需物理数据库连接数；低并发 Event Functions 也能通过执行环境复用与全局作用域缓存连接稳定运行。在连接数远低于数据库上限时引入 RDS Proxy 只会徒增 `F_n` 固定成本与一跳网络延迟。
- **出处**：`merged v2` §8 SL AWS Lambda（L5282）、SL Code optimization（L5313）、附录 A4（L12107、L12111）；`lambda-dg-kb/09-web-functions.md` §1（L14）、§8（L93）。

### SEED-DATA-06
- **维度标签**：`数据层`、`计算形态`、`被路由的方式`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`、`Amazon S3`、`Amazon DynamoDB`、`Amazon RDS`、`Amazon ElastiCache`、`Amazon EFS`
- **情境**：部分拆出的 Lambda 组件需要访问 VPC 内的私有数据层（RDS / Aurora / DocumentDB / ElastiCache / EFS），而另一部分仅访问 S3 / DynamoDB / SQS 等公网端点托管服务；同时 VPC 内函数可能还需读写 S3 或 DynamoDB。
- **倾向**：**仅将确实需要访问 VPC 内私有资源的 Lambda 附着到 VPC**（Event Functions 放私有子网 + Hyperplane ENI；Web Functions 通过 `HomeRegion` 的 egress network connector 出站），其余函数保持默认非 VPC 运行；已在 VPC 内的组件访问 `Amazon S3` 和 `Amazon DynamoDB` 时，一律配置**免费的 Gateway VPC Endpoint**，不经 NAT Gateway 绕行以控制 `F_n` 与流量费。
- **理由**：Lambda 附着 VPC 后默认无公网访问（即使放在公网子网也不分配公网 IP），且共享 Hyperplane ENI 受每 Region 默认 250 ENI 软上限及子网 IP 数量约束（同 AZ 同安全组可共享 ENI）；若为访问 S3/DynamoDB 额外部署 NAT Gateway 会引入显著的按小时固定费与流量处理费，而 Gateway VPC Endpoint 对 S3/DynamoDB 完全免费且流量不经公网。
- **出处**：`merged v2` §8 AWS Fargate or AWS Lambda?（L7467–7471）、§10 SL Leverage VPC endpoints（L9312–9314）、COST04-BP03（L9505–9507）；`lambda-dg-kb/04-event-functions-configuration.md` §6（L65–77）；`lambda-dg-kb/09-web-functions.md` §6.2（L73–77）；`lambda-dg-kb/11-security-iam-networking-and-governance.md` §3（L50–56）。

### SEED-DATA-07
- **维度标签**：`数据层`、`交互方式`
- **服务标签**：`Amazon S3`、`Lambda Event Functions`
- **情境**：单体处理用户上传的非结构化文件、图片/视频媒体、缩略图、文档附件或批处理输入/输出（典型如 H2 覆盖的 Immich 文件处理类应用），原单体可能将其写入本地文件系统目录或关系型数据库大字段（BLOB）。
- **倾向**：优先迁至 `Amazon S3` 通用对象存储，而非继续存放在关系型数据库 BLOB 或计算节点本地磁盘；后续缩略图生成、元数据提取或转码等异步流水线可直接通过 S3 对象事件通知触发 `Lambda Event Functions`（或经 SQS 缓冲后处理）。
- **理由**：S3 专为非结构化对象（单对象可达 50 TB）与读多写少场景优化，按实际容量与请求计费且天然与无状态计算解耦，避免数据库膨胀与本地盘绑定；同时 S3 原生事件机制可直接驱动异步加工链路，无需轮询目录。
- **出处**：`merged v2` §1 SL Data layer（L239）、Design principles（L280）、§3 REL04-BP01（L1176）、REL05-BP06（L1607）、§9 PERF03-BP01（L7830）、Choosing an AWS storage service（L8534、L8569、L8697）；`lambda-dg-kb/02-design-playbook.md` §5.1–5.2（L118、L137）。

### SEED-DATA-08
- **维度标签**：`数据层`、`计算形态`
- **服务标签**：`Lambda Event Functions`、`Lambda Web Functions`
- **情境**：文件处理、ETL 或 ML 推理组件在单次执行过程中需要临时本地工作空间（如暂存下载的原始媒体、转码/压缩中间产物、临时解压包或只读静态资产/模型权重缓存）。
- **倾向**：若所需临时空间在 `512 MB–10,240 MB` 以内且无需跨执行环境共享，在 `Lambda Event Functions` 中优先使用 `/tmp` 临时存储（按需调大配置，并在每次调用结束清理大文件防磁盘节流）；在 `Lambda Web Functions` 中须严格遵守 **`/tmp` 固定 512 MB（C1）** 的硬上限，超出则换用 Event Functions、S3 流式处理或 Fargate/EC2；**严禁**依赖 `/tmp` 保存跨调用持久状态或敏感用户数据。
- **理由**：`/tmp` 是按执行环境隔离的本地临时空间，零额外网络挂载延迟，且在温热环境复用时可缓存只读静态资源以缩短耗时；但执行环境随时可能回收，跨调用保留无保证，且在多并发或复用环境下残留用户数据存在泄露风险。
- **出处**：`merged v2` §1 SL Design principles（L277）、附录 A4（L12107、L12109、L12157）；`lambda-dg-kb/02-design-playbook.md` §5.2（L137–138）；`lambda-dg-kb/04-event-functions-configuration.md` §1（L12）、§3（L37–40）；`lambda-dg-kb/09-web-functions.md` §10（L118）。

### SEED-DATA-09
- **维度标签**：`数据层`、`计算形态`
- **服务标签**：`Amazon EFS`、`Amazon S3 Files`、`Amazon S3`、`Lambda Event Functions`、`ECS Fargate / Express Mode`、`EC2`
- **情境**：多个计算节点（EC2 / Fargate 任务 / Lambda Event Functions）需要并发共享读写同一个持久 POSIX 文件系统，或单次处理依赖的共享模型/大文件超过 Lambda `/tmp` 上限（10 GB）且无法改写为纯对象 API 流式读写。
- **倾向**：若文件系统本身就是数据的主存储，选用 `Amazon EFS`；若数据原本已以 `Amazon S3` 为系统主库、仅部分工具/函数需要同时通过 NFS 文件路径访问，选用 **`Amazon S3 Files`**（避免数据双份复制）。两者均需 VPC 网络与挂载目标配置，且**不可与 Lambda SnapStart 同时使用**；不要把 EFS 当高频小文件数据库使用。
- **理由**：EFS 提供跨多实例/容器/函数的弹性 NFS 共享存储；2026 年推出的 S3 Files 直接为 S3 桶提供带文件锁与 POSIX 权限的托管 NFS 挂载（支持 EC2、Lambda、ECS、EKS），消除在对象存储与文件存储间搬运数据的开销；但两者均依赖 VPC 挂载并引入网络文件访问延迟与权限/吞吐评估负担。
- **出处**：`merged v2` §9 Choosing an AWS storage service（L8522–8526、L8533、L8538、L8568、L8675、L8696、L8701、L8705）；`lambda-dg-kb/02-design-playbook.md` §5.2（L137、L139）、§8（L167）；`lambda-dg-kb/04-event-functions-configuration.md` §7（L81–84）。
- **被取代的旧出处**：传统“只要计算层需要 POSIX 文件路径挂载就必须把数据迁入/复制到 EFS”的二选一做法——已被 2026-11 Storage Decision Guide（L8523、L8705）与 Lambda Developer Guide（`04-event-functions-configuration.md` L82）新增的 `S3 Files` 补充细化。

### SEED-DATA-10
- **维度标签**：`数据层`、`计算形态`
- **服务标签**：`Amazon EBS`、`EC2`、`Amazon EFS`、`Amazon S3`
- **情境**：组件强依赖低延迟、高吞吐、高 IOPS 的直连持久块存储（如重磁盘随机 I/O 的本地索引、大型本地暂存盘或需要高达 64 TiB / 80,000 IOPS / 2,000 MiB/s 的 `gp3` 卷），或无法接受网络文件系统与对象存储的访问延迟。
- **倾向**：选择 `Amazon EBS` 作为持久块存储，并将该组件计算形态绑定在 `EC2` 上；若组件计划迁往无状态 `Lambda` 或多任务共享存储的 `ECS Fargate`，不得假设可挂载 EBS（须改用 `S3`、`EFS` / `S3 Files` 或 Fargate 最高 200 GiB 的临时存储）。
- **理由**：EBS 是面向单台 EC2 实例直连优化的持久块设备，提供最低延迟与稳定高 IOPS，但不支持作为跨多无服务器实例的通用共享文件系统；将其留在 EC2 侧可避免在非匹配形态上强行绕行。
- **出处**：`merged v2` §9 PERF03-BP01（L7830）、Choosing an AWS storage service（L8520、L8532、L8567、L8592、L8695、L8817–8822）；§8 AWS Fargate or AWS Lambda?（L7370）。
- **被取代的旧出处**：`merged v2` §8 Lightsail/Elastic Beanstalk/EC2（L7580）记载的 EBS 64,000 IOPS 上限——已被 2026-11-24 Storage Decision Guide（L8592，`gp3` 最高 64 TiB、80,000 IOPS、2,000 MiB/s）更新。

### SEED-DATA-11
- **维度标签**：`数据层`、`计算形态`、`是否拆出`
- **服务标签**：`Amazon RDS`、`Amazon Aurora`、`Amazon ElastiCache`、`Amazon DynamoDB`
- **情境**：A1 静态分析发现单体在应用进程内存或本地磁盘中维护了跨请求状态（如登录 Session、工作流中间态、内存计数器、本地定时锁或粘性用户上下文）。
- **倾向**：在将该模块拆出至 `Lambda` 或水平扩缩的 `ECS Fargate` 前，必须先将状态拆分为“必须持久化的应用/会话状态”与“可重算的临时缓存”，并将前者**外置到共享存储**；若强耦合进程内状态在 C 阶段改造成本过高且难以解耦，则在 B2 倾向保留在单体（`EC2`）或单组常驻容器内，禁止盲目迁入 Lambda。
- **理由**：节点本地状态强制粘性会话，导致任意节点替换、缩容或扩缩都会丢失会话并阻塞水平扩展；Lambda 执行环境短生命周期且按设计 Share Nothing（Web Functions 虽可在同环境并发请求间共享内存，但仍随时缩容回收且要求线程安全），只有将持久态外置，计算节点才能互换与无状态化。
- **出处**：`merged v2` §3 REL05-BP06（L1577–1609）、§8 AWS Fargate or AWS Lambda?（L7362）；`lambda-dg-kb/02-design-playbook.md` §5.2（L137）；`lambda-dg-kb/09-web-functions.md` §8（L93–96）。

### SEED-DATA-12
- **维度标签**：`数据层`
- **服务标签**：`Amazon DynamoDB`、`Amazon ElastiCache`、`Amazon RDS`、`Amazon Aurora`
- **情境**：需要为外置的会话（Session/Cookie，遵循 H7/H3）、幂等去重记录或轻量共享运行态选择承载体，在“复用方案 A 主库表”“新建轻量 DynamoDB 状态表”与“新增 Amazon ElastiCache 集群”之间权衡。
- **倾向**：若访问量中低、延迟可接受毫秒级且已有同档托管主库，B 阶段优先**复用主库表**或引入**轻量 `Amazon DynamoDB`（On-Demand）状态表**（按请求计费，几乎不增加 `F_n` 固定成本）；仅当会话/状态访问需要微秒级读延迟、极高并发吞吐，或原单体已深度依赖 Redis/Valkey 数据结构（如 pub/sub、排行榜、限流滑动窗口）时，才引入 `Amazon ElastiCache`（在 H1 单 Region 口径下，无需额外引入主打多 Region 主动-主动写入的 `Amazon MemoryDB`）。
- **理由**：DynamoDB 是天然面向键值会话存储的全托管无服务器库（单桁毫秒延迟、免连接池、On-Demand 零空闲固定费）；复用主库表可避免新增任何组件与固定费用；ElastiCache 虽然提供微秒级读与丰富内存数据结构，但会引入新的常驻费用/VPC 依赖与运维面，在无明确微秒延迟或 Redis 语义刚需时容易抬高 `F_n`。
- **出处**：`merged v2` §3 REL05-BP06（L1603、L1608）、§9 PERF03-BP01（L7822）、Choosing an AWS database service（L8059、L8155、L8196、L8212、L8218–8219）。

### SEED-DATA-13
- **维度标签**：`数据层`、`被路由的方式`
- **服务标签**：`Amazon ElastiCache`、`Amazon API Gateway`
- **情境**：应用存在热点读查询或重复 API 响应，评估是否在 B 阶段主方案中引入远程读缓存（`Amazon ElastiCache`）或 `Amazon API Gateway` 响应缓存，或将其留待 D-local 按实测决定。
- **倾向**：仅对**读远多于写、数据变更频率低、可容忍一定 TTL 过期延迟且预期缓存命中率 ≥ 80%** 的共享热点数据引入远程缓存（且缓存键应按数据变化维度而非调用者身份划分，除非数据按用户隔离）；**严禁**对高频变更数据加缓存，也**严禁**把缓存当作持久存储（须支持失效回源与降级）；若 B 阶段无法确认命中率或写后读一致性边界，默认先不加缓存，留给 D-local 基于 E-init 慢查询归因再决定。
- **理由**：缓存高频变更数据会导致持续失效与低命中率（< 80% 往往意味着缓存无益或尺寸不足），白白增加一跳网络延迟与固定成本；同时缓存驱逐或重启若缺乏回源保护与预热，会反向冲垮主库。
- **出处**：`merged v2` §9 PERF03-Data management（L7789、L7798）、PERF03-BP05（L7968–7999、L8005）、Choosing an AWS database service（L8155、L8218）。

### SEED-DATA-14
- **维度标签**：`数据层`、`拆分粒度`
- **服务标签**：`Amazon DynamoDB`、`Amazon RDS`、`Amazon Aurora`、`Amazon DocumentDB`
- **情境**：在 B2 完成方案 A 主库配置的同时，需基于 A1 的表结构与访问模式画像，预先识别适合在 D-arch 阶段试切 `Amazon DynamoDB` 的候选表或独立服务（H5 方案 C）。
- **倾向**：若某独立服务或表组满足——① 以主键/键值点查或少量已知索引查询为主、访问模式可完全枚举；② 不需要跨表 JOIN、复杂聚合或跨多实体强一致 ACID 事务（典型如会话表、购物车、用户配置、任务/设备状态、幂等记录）；③ 流量呈高突发、间歇或可归零特征——在 B2 将其预标入 `d_arch_candidates`（标记为 **DynamoDB On-Demand 候选**），B 主方案仍保留方案 A 主库以维持 Q1.7 控制变量（详细数据建模与索引设计归 `seed-d-tuning.md`）。
- **理由**：DynamoDB 属于无服务器运维（Serverless operations）的键值库，无需管理实例与连接池，On-Demand 模式按实际读写计费且可提供单桁毫秒延迟与百万级 QPS 自动扩展；将其预标入 D-arch 可在 E 阶段与方案 A 形成清晰消融对照，仅在通过 H3 功能门槛且性能/成本更优时保留。
- **出处**：`merged v2` §1 SL Data layer（L237）、§9 PERF03-BP01（L7822、L7826）、SL DynamoDB on-demand and provisioned capacity（L8010–8016）、Choosing an AWS database service（L8080、L8196、L8212）；`decision-playbook` §4（L106）。

### SEED-DATA-15
- **维度标签**：`数据层`
- **服务标签**：`Amazon Aurora Serverless v2`、`Amazon Aurora DSQL`、`Amazon Aurora PostgreSQL`、`Amazon RDS`
- **情境**：关系型单体需要保留 SQL 关系模型与多表事务（不适合改为 DynamoDB），但整体流量波动剧烈或存在长时间低负载/空闲窗口（如 L0/L1 为主），固定规格托管库成为改版 `F_n` 的主要固定成本项，需在 B2 预判 D-arch 的无服务器关系型替代方向。
- **倾向**：
  1. 若存在 C5 依赖（`pgvector` / `PostGIS` / `pg_trgm`、存储过程/触发器、多库、临时表、非 `C` collation）或为 MySQL 引擎，预标 **`Amazon Aurora Serverless v2`** 入 `d_arch_candidates`（注意 Aurora Serverless v1 已于 2025-03-31 停止支持，不得选用）；
  2. 若为 PostgreSQL 引擎且**无任何 C5 限制**、可接受乐观并发控制（写冲突在提交时返回序列化错误需应用重试）、固定 `Repeatable Read` 隔离级别及单事务修改 ≤ 3,000 行上限，则可额外预标 **`Amazon Aurora DSQL`** 入 `d_arch_candidates`（免 VPC 配置、零实例运维、空闲可缩容至零）。
- **理由**：Aurora Serverless v2 提供完整 Aurora 特性面与自动 ACU 扩缩（属 Serverless capacity），适合高波动关系负载；Aurora DSQL 属 Serverless operations，彻底消除数据库实例、连接池代理与 VPC 耦合，但受限于较窄的 PostgreSQL SQL 特性面与乐观锁语义，须在 D-arch 结合实际功能测试与延迟/成本消融验证。
- **出处**：`merged v2` §9 Choosing an AWS database service（L8080–8081、L8084、L8094、L8120–8122、L8140–8148、L8194–8195、L8206–8207）；`decision-playbook` §4（L106）。

---

## 三、覆盖范围、文档冲突与依据空白说明

### 1. B2 数据与存储核心决策覆盖核对

| 决策子域 | 覆盖条目 | 与流水线边界对齐说明 |
| --- | --- | --- |
| 方案 A 主库引擎选型（H5 / Q1.7 / C5） | `SEED-DATA-01`–`03` | 锁定固定规格托管库对照口径，硬过滤 C5 扩展/存储过程/触发器，覆盖 PostgreSQL/MySQL 与 MongoDB→DocumentDB。 |
| 连接管理与 VPC 数据通路 | `SEED-DATA-04`–`06` | 显式权衡 RDS Proxy 防连接风暴 vs `F_n` 固定成本；明确 Lambda 仅按需入 VPC 及免费 S3/DynamoDB Gateway Endpoint。 |
| 存储选型（面向 H2 文件/媒体/ML） | `SEED-DATA-07`–`10` | 完整覆盖 `S3` / `S3 Files` / `EFS` / `/tmp`（含 C1 Web Functions 512 MB 限制）/ `EBS`（仅 EC2）。 |
| 状态、会话与缓存外置 | `SEED-DATA-11`–`13` | 区分持久态与可重算缓存，对比主库表 vs 轻量 DynamoDB vs ElastiCache，明确 ≥ 80% 命中率与非持久原则。 |
| 预标注 D-arch 候选 | `SEED-DATA-14`–`15` | 简明界定 DynamoDB / Aurora Serverless v2 / Aurora DSQL 的预标判据，不展开 D 阶段细粒度建模。 |

### 2. 本次整合发现的来源冲突与版本演进

1. **`S3 Files` 重塑“对象存储 vs 共享文件系统”边界（`SEED-DATA-09`）**：2026-11-24 Storage Decision Guide（L8523、L8538、L8675、L8701、L8705）与 2026-11-27 Lambda Developer Guide（`04-event-functions-configuration.md` L82）新增 `Amazon S3 Files`（对现有 S3 桶提供托管 NFS 挂载），取代了过去“只要函数/容器需要 POSIX 路径就必须迁入/复制到 EFS”的旧二选一假设。
2. **EBS `gp3` 性能上限更新（`SEED-DATA-10`）**：2026-11-24 Storage Decision Guide（L8592）将 `gp3` 上限更新为 **64 TiB / 80,000 IOPS / 2,000 MiB/s**，取代旧文档（§8 L7580）的 64,000 IOPS 描述。
3. **Aurora Serverless v1 退市与 ElastiCache 单 Region 持久化（`SEED-DATA-12`、`SEED-DATA-15`）**：2026-11-24 Database Decision Guide 明确 Aurora Serverless v1 已于 2025-03-31 EOL（L8084），且单 Region 下 Valkey 9.0+ 节点模式 ElastiCache 已具备持久化主库能力（L8218–8219），在 H1 单 Region 假设下无需引入 MemoryDB。

### 3. 本地文档依据薄弱点（待实测或后续补资料）

1. **RDS Proxy 的并发拐点与 `F_n` 权衡**：本地文档仅定性建议高并发 Lambda 接 RDS 用 RDS Proxy，缺少“并发低于多少时直连+连接池即可、高于多少才值得承担 RDS Proxy 按 vCPU 小时费”的定量参考，也缺少 `Lambda Web Functions`（单环境多并发）直连 RDS vs RDS Proxy 的实测数据。
2. **`S3 Files` 的性能与计费先验**：2026-11 新特性在本地文档仅有高层定位对比（vs EFS），缺少延迟/吞吐曲线、挂载开销与计费细节，在 H2 媒体处理应用上需结合实测评估。
3. **低负载会话外置的 `F_n` 对比**：ElastiCache Serverless 最小计费基线 vs 轻量 DynamoDB On-Demand vs 复用主库表在低负载（L0–L2）下的实际延迟与成本差异缺乏定量先验，需靠 E 阶段实测校准。
