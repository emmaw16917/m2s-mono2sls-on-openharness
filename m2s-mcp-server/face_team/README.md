# Immich 人脸拆分自动化

这个可选入口只处理 Immich v3.4.2 的人脸 ML 请求，运行在原 M2S 调度器上。现有流水线、CLIP 入口和人脸基线均保持原样。

## 自动化做到哪一步

1. 从 TypeScript 客户端、FastAPI 入口、Python 任务定义和识别模型依赖中读取 4 个方法及 3 组任务。客户端和服务端约定不同、缺少依赖或选定范围与原基线不符时停止。
2. 从已通过本地验收的 [人脸基线](../../examples/immich-face-local/README.md) 找出源码、模型和运行环境。校验 13 个原始用例，复制冻结的原服务对照数据。建立新工作区，入口初始为不可运行的占位文件。
3. 调度器依次安排方案、入口生成、镜像与 SAM 模板构建、本地验证、复核和收尾。生成的 `face_app.py` 在镜像内直接作为 ASGI 应用启动，保留官方解析和推理。旧入口不作为启动命令。模型、缓存、分流网关、镜像基础配置和验收工具仍使用已验证的固定实现。
4. 新结果须通过冻结 HTTP 比较、Lambda 模拟、官方客户端以及停机检查。复核绑定方案、入口、镜像、验证记录和客户端证据。保留工作区和参与验收的源码，移动或改写这些文件会使复核失效。

自动发现仅覆盖该版本能识别的调用关系。选择人脸是本实验的既定目标，不根据成本或性能自主选择迁移对象。CLIP、OCR、缺少一项人脸任务、其他模型、混合请求都交回原服务。此入口不会同时部署 CLIP 和人脸。

## 免费本地执行

使用项目 Python 3.12 环境。在 `m2s-mcp-server` 目录运行，提前配置 `M2S_TOOLS_ROOT` 指向包含 br 的工具目录，并准备基线所需的本地 Docker 镜像。基线是已验收的工作目录，保留其中引用的文件。下面路径以当前项目父目录为例。

```powershell
$env:M2S_AWS = '0'
$env:M2S_TOOLS_ROOT = (Resolve-Path '..\..\tools\m2s-v3').Path
$python = '..\..\envs\m2s-venv\Scripts\python.exe'
$source = '..\..\research\immich-v3.4.2'
$base = '..\..\research\immich-face-adaptation\local-01'
$ws = '..\..\research\immich-face-automation\trial-' + [guid]::NewGuid().ToString('N')
& $python -X utf8 -B -m face_team.runner discover --source $source
if ($LASTEXITCODE -ne 0) { throw '无法确认请求边界' }
& $python -X utf8 -B -m face_team.runner prepare --baseline-workspace $base --workspace $ws
if ($LASTEXITCODE -ne 0) { throw '未通过基线检查' }
& $python -X utf8 -B -m face_team.runner run --workspace $ws
if ($LASTEXITCODE -ne 0) { throw '请查看 coord/report.md' }
& $python -X utf8 -B -m face_team.runner check --workspace $ws
```

`discover` 可单独使用。`prepare` 要求新目录。只想复核已有结果时运行 `check`，无需重新调用模型或启动容器。运行 `python -m pytest -q face_team/test_automation.py` 可做离线回归。

## 如何区分生成方式

- 默认 `offline-generator` 使用本地规则完成计划、代码生成和证据检查，实际执行调度、提交和镜像验收。报告中 `real_agent_run` 为 false，不能当作大模型迁移成功率。
- 真实 OpenHarness 模式需要另建工作区，在获得模型费用授权后给 `run` 同时提供 `--allow-model-calls` 和 `--token-budget 数值`。该数值是本工作区的累计控制目标，按日志统计，无法硬性限制在途调用费用。一个工作区不能切换模式。
- 真实模型任务会收到两个允许写入的文件的绝对路径和提交指令。规划与实现角色还会收到经哈希核对的 Immich v3.4.2 源码片段，复核角色收到当前验收证据。无需列目录或执行 shell 命令。这套说明已在真实模型本地试跑中通过，集成时用保存的任务记录做离线比对。离线生成模式保持原样。
- `verification/face_team_result.json` 给出结果和执行方式，`verification/face_validation.json` 汇总客户端、分流、置信度和向量差异等证据。只有 `check` 复核后的 `LOCAL_PASS` 表示本地通过。整站、人物聚类、AWS 与性能优化不在此范围内。
