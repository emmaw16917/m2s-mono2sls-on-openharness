# Immich 联合拆分的 OpenHarness 模型入口

`python -m joint_team.agent_runner` 运行有预算控制的模型任务。`python -m joint_team.runner` 保留原来的免费规则模式。两个入口各用独立的新工作区。默认不开 AWS，模型入口在 AWS 开启时拒绝启动。

## 本地执行范围

针对 Immich v3.4.2，复用两份模型生成、已本地验收的工作区及对应镜像。需保留官方源码、原模型和公开样例、原始验证记录和本地 Docker 镜像。工作区保存了这些文件的位置。需要项目 Python 环境、Git、br、本地 Docker 和已配置好 m2s-server 的 OpenHarness。

1. 规划角色读取四份已核对摘要的源码片段和调用事实，写出方法归属、任务依赖、保留策略及理由。
2. 实现角色根据方案和镜像清单写出实际的 `candidate/output/joint/routes.json`。检查器将两份输出与官方调用约定、镜像 ID、模型名称和固定边界比对。失败时停止，不用预制答案覆盖。
3. 工具根据模型配置生成绑定该配置摘要的 `candidate/output/joint/joint_gateway.py`。执行的 Python 代码来自可信编译器和已有转发函数。
4. 工具在 Docker 内部网络启动四个容器，核对启动日志、目标访问记录和 17 个请求。两个单项服务使用既有镜像。退出时清理本次临时容器与网络。
5. 复核角色检查当前的方案、路由与逐项验证结果，提交带有当前验证编号、摘要和理由的验收结论。
6. 调度器核对三个角色的实际写入、用量、提交记录和全部任务状态后收尾。

## 操作

在 m2s-mcp-server 目录执行。以下路径对应本地实验目录。准备和复核不产生付费模型调用。

```powershell
$env:M2S_AWS = '0'
$env:M2S_TOOLS_ROOT = (Resolve-Path '../../tools/m2s-v3').Path
$python = '../../envs/m2s-venv/Scripts/python.exe'
$clip = '../../research/immich-clip-adaptation/generation-step/accepted-workspace'
$face = '../../research/immich-face-automation/agent-trial/workspace'
$ws = '../../research/immich-joint-automation/model-run/trial-' + [guid]::NewGuid().ToString('N')
& $python -X utf8 -B -m joint_team.agent_runner prepare --workspace $ws --clip $clip --face $face
if ($LASTEXITCODE -ne 0) { throw '准备失败，请核对本地验收记录与模型配置' }
```

仅在明确同意费用和额度后给 `$budget` 赋正整数值，并执行下列命令。可多次提供 `--hide 目录` 以额外限制角色读取其他目录。

```powershell
& $python -X utf8 -B -m joint_team.agent_runner run --workspace $ws --allow-model-calls --token-budget $budget
if ($LASTEXITCODE -ne 0) { throw '请检查任务报告和日志，不要直接重复付费启动' }
```

复核已有结果时将 `$ws` 指向对应的模型工作区，直接检查即可。

```powershell
& $python -X utf8 -B -m joint_team.agent_runner check --workspace $ws
```

模型调用限每个角色一次启动、每次最多 8 轮。异常工具、错误或额度不足会停止自动推进。按工作区的 stream.jsonl 累计输入与输出 tokens，预留在途调用余量。日志有延迟，实际用量以服务商账单为准。此控制无法在服务商端硬性截断请求。

## 证据

- 顶层 `verification/agent_result.json` 表示模型整链结果，包含模型名称、分角色用量、验证编号和实跑标记。只有 `check` 通过后才能使用。
- `storage/agent_plan.json` 和 `storage/agent_review.json` 为规划和复核角色写入的文件。实现角色直接写入实际加载的 routes.json。
- `candidate/verification/joint_validation.json` 记录工具侧的 HTTP 检查。其 offline-generator 字段只描述本地执行的自动裁判。整个工作区是否使用了真实模型，应查看顶层结果和角色日志。
- `coord/report.md` 为调度报告。原始工作区可能包含本机配置和路径，分享时宜选用汇总记录。

这里只对预先指定的 CLIP 和人脸两个服务做联合生成。混合请求整体交回保留服务。未覆盖完整 Immich 业务、真实云部署、性能或跨应用自动选型。
