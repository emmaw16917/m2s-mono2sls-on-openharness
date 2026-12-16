# 可选 CLIP Agent 本地入口

这是对已准备好的 Immich v3.4.2 CLIP 基线进行适配的独立入口，复用现有 Dispatcher 的任务、权限、重试和检查接口。**不替换原 `v2-split` 流水线，不改变默认模型和旧验收门禁。**

任务顺序：方案 Agent 核对边界 → 实现 Agent 处理 CLIP 入口 → 工具构建镜像 → 工具运行本地验收 → 复核 Agent 阅读证据 → 收尾。

范围固定为 CLIP，模型为准备基线时选定的模型。人脸、OCR、混合和未知请求仍走保留服务。默认以已验证的 CLIP 配方为起点；显式 `prepare --generate` 则从不可运行的占位入口开始，让实现 Agent 根据官方源码生成 CLIP 入口。两种模式均固定运行环境、模型、迁移边界和镜像配方，不支持自动发现任意应用的架构或从空白生成通用混合迁移方案。

## 准备与运行

在 `m2s-mcp-server` 目录使用项目 Python 环境。需要现有的 `br` 工具（`M2S_TOOLS_ROOT`）、本地 Docker、官方源码/模型缓存、固定 RIE，以及先前完成冻结基线和镜像验证的工作区。复用原环境，不增加依赖。使用下面的真实路径替换占位符：

```powershell
python -m clip_team.runner prepare --workspace <新的候选目录> --baseline-workspace <已验证基线工作区> --source <Immich源码目录> --baseline <CLIP基线目录> --reference <baseline-results.json> --rie <aws-lambda-rie>
python -m clip_team.runner status --workspace <候选目录>
```

`prepare --generate` 仍需要上述已冻结基线工作区，用来复用原始结果、运行环境和只读输入；不会复制成品 CLIP 入口或旧候选的验收结果。实现 Agent 不能读取已知成品入口和旧基线工作区。生成代码由工具检查，再独立构建和验收；不把“入口自动生成”称为架构自动选择。省略该参数保留原有适配行为。

`prepare` 不调用模型、不部署云资源；它保留原始响应作为比较依据，不继承旧候选的 PASS。复制输入或框架发生变化时需要重新准备，不要手动改绑定文件。

下面这条会调用配置中的模型，应获得模型预算授权后使用：

```powershell
$env:M2S_AWS='0'
python -m clip_team.runner run --workspace <候选目录> --allow-model-calls --token-budget <本工作区累计token上限>
```

只有显式的许可参数和正数预算才能启动。预算按现有 OpenHarness usage 日志累计；独立监测不等待任务板调用返回，有运行中的 Agent 时，按已观测最大单轮用量的两倍预留停止余量，可能提前停机。无法读取用量时也停止。在途请求、日志延迟和单轮用量突增使它仍不是硬断费上限。续跑使用同一工作区和累计额度。失败会进入原有 `needs_human` 门禁，不能把人工接受当作通过工具验收。解决原因后可用原 `coord.dispatcher resolve --ws ... --task ... --reopen --comment ...` 重开失败任务，再运行此入口；不要用旧入口 `run` 加载本模板。

各角色直接获得所需的输入摘要。完整输入清单继续由工具校验；实现 Agent 应说明现有适配器是否满足要求，只针对具体差异修改。是否节省真实模型 tokens 仍需付费复测，离线测试不能证明节省比例。

## 如何判断结果

```powershell
python -m clip_team.runner check --workspace <候选目录>
```

结果位于 `verification/clip_team_result.json`，原始证据在 `verification/clip-runs/<本次ID>/`。`LOCAL_PASS` 仅代表本范围本地验收通过；应同时查看 `execution`、`real_agent_run` 和 `implementation_mode`（`adapt` / `generate`）。生成模式的部署配置仍由现有工具根据固定配方生成，不是 Agent 自主选型。`scripted-replay` 表示模拟 Agent 决策，不能作为模型迁移成功率或成本数据。

工具重新计算冻结 HTTP 用例、向量、分流路径、官方 Repository 调用、两种冷启动次序、故障表现，并检查证据与当前源码/镜像绑定。由工具产生单独的 4 GiB 临时空间 SAM 模板，原 2 GiB 基础模板不被覆盖。本地 Docker 使用内部网络，不发布宿主机端口；运行后清理本次容器与网络。

实现 Agent 无权写冻结基线和验证结果；改动源码后旧结果失效。通过本地验收仍不代表 AWS 实测、完整 Immich 服务、性能收益或原整条流水线通过。

免费集成测试入口在 `tests/clip_scripted_worker.py --drive <候选目录>`：它通过真实 Dispatcher 和提交协议运行，但只接管已知正确源码，不检验真实模型能否完成适配。工具会真实构建、运行 Docker 并验收。它不是生产 Agent 入口。
