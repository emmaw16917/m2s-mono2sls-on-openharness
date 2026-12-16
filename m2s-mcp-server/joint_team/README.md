# Immich 联合拆分的本地自动化

独立运行 `joint_team` 即可把两份验收通过的 Immich v3.4.2 结果组合成一个分流网关。使用原 M2S Dispatcher、任务板、范围检查、提交和复核机制。三个角色由本地 Python 规则执行，入口不启动 OpenHarness 大模型，不能用这个结果统计真实模型成功率。

## 输入与范围

- CLIP 真实模型自动生成的 LOCAL_PASS 工作区，以及人脸检测与识别真实模型生成的 LOCAL_PASS 工作区。需保留原目录结构、对应的两份镜像、官方源码和本地样例。代码从记录中读取具体路径，核对两份结果使用同一份源码。
- 目标固定为 ViT-B-32__openai 和 buffalo_s。程序从客户端与 ML 代码核对 encodeImage、encodeText、detectFaces 和 OCR 的调用关系。人脸检测、识别必须成对。混合、OCR 和不确定请求保留在原服务。没有按成本自主决定迁移目标。
- 复用既有的镜像入口和 HTTP 转发函数，自动生成联合方案、分流规则以及使用该规则的网关 Python 入口。不重建单项镜像，不接管原流水线。不运行完整 Immich Server、云端 Lambda 或性能测试。

## 运行

在 m2s-mcp-server 目录下使用已有的项目 Python、Git、br 和本机 Docker。以下相对路径对应当前实验目录。使用新的工作区，避免覆盖历史记录。

```powershell
$env:M2S_AWS = '0'
$env:M2S_TOOLS_ROOT = (Resolve-Path '../../tools/m2s-v3').Path
$python = '../../envs/m2s-venv/Scripts/python.exe'
$clip = '../../research/immich-clip-adaptation/generation-step/accepted-workspace'
$face = '../../research/immich-face-automation/agent-trial/workspace'
$ws = '../../research/immich-joint-automation/run-' + [guid]::NewGuid().ToString('N')
& $python -X utf8 -B -m joint_team.runner prepare --clip $clip --face $face --workspace $ws
if ($LASTEXITCODE -ne 0) { throw '请核对前置验收与源码版本' }
& $python -X utf8 -B -m joint_team.runner run --workspace $ws
if ($LASTEXITCODE -ne 0) { throw '请查看工作区的 coord/report.md' }
& $python -X utf8 -B -m joint_team.runner check --workspace $ws
if ($LASTEXITCODE -ne 0) { throw '验收证据不完整或与当前产物不符' }
```

对已成功的工作区使用 `check` 即可离线核对，`run` 也会直接检查已保存的成功结果。离线单元测试可用 `python -m pytest -q joint_team/test_joint_team.py`。

## 六步与产物

| 任务 | 产物或验证内容 |
| --- | --- |
| JOINT-P1 | 规划角色核对输入，写入 `storage/joint_plan.json` |
| JOINT-I1 | 实现角色依据方案写入 `output/joint/routes.json`，列明两份镜像、模型、任务组合和默认去向 |
| JOINT-BUILD | 将路由配置摘要绑定到新生成的 `output/joint/joint_gateway.py`，检查 Python 代码 |
| JOINT-VERIFY | 在 Docker 内部网络加载新网关，核对启动记录中的代码和配置摘要，使用原有联合验收工具检查 11 个正常阶段请求和 6 个停机阶段请求 |
| JOINT-R1 | 复核角色校验请求、网关日志、真实后端访问记录及当前候选的摘要，写入 `storage/joint_review.json` |
| JOINT-DONE | 记录 `verification/joint_result.json`，核对任务历史和验收材料 |

网关代码与 routes.json 需一起放在已准备的网关容器中，依赖已有镜像中的运行时与策略。仅复制这两个文件无法单独启动整个服务。验收会自动准备其余文件，临时容器与网络在退出时清理。

`verification/joint_validation.json` 包含逐项检查。错误输入预期返回 422，所选后端停机时预期返回 502，另一服务与混合推理仍应返回 200。结果的 `execution` 为 `offline-generator`，`real_agent_run` 为 false。调度报告中的模型名来自环境配置，是否实际调用模型应以执行方式和用量记录为准。
