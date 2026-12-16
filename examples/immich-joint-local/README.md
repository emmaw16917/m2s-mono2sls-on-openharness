# Immich v3.4.2 联合拆分与本地验收

这个可选示例让已生成的 CLIP 和人脸识别服务同时接入一个 HTTP 入口。它复用已经通过验收的两个镜像、原请求和对照结果。不会修改原流水线，启动 Agent，构建镜像或访问 AWS。

| 请求 | 处理位置 |
| --- | --- |
| `POST /predict` 仅包含已打包的 CLIP 图像或文本任务 | CLIP 服务，ViT-B-32__openai |
| 同一请求中只有完整的人脸检测与识别任务 | 人脸服务，buffalo_s |
| 两种任务混合、OCR、非指定模型、人脸任务不完整、无法确定任务、其他路径 | 保留的 Immich ML 服务，原样转发 |

网关使用已有的 M2S 范围规则、人脸配对规则和 CLIP 模型校验。只选一个后端。目标停机时返回 502，避免重复推理。保留服务用同版本官方 ML 应用加载两种模型，混合请求由它完整处理。本地未准备 OCR 权重，OCR 只检查分流和错误响应。

## 运行

在仓库根目录使用已有 M2S Python 环境和本机 Docker。需要保留以下本地材料。

- `--clip` 指向 CLIP 真实模型自动生成且 LOCAL_PASS 的工作区。
- `--face` 指向人脸真实模型生成且 LOCAL_PASS 的工作区。两份工作区均需保留原路径、验证记录和本机 Docker 镜像。
- `--inputs` 指向已有的公开人脸样例和原始模型目录，包含 astronaut.png、detection.onnx 与 recognition.onnx。读取时核对固定摘要。
- `--out` 为独立的新目录。使用全新目录可以保留此前的结果。

```powershell
python examples/immich-joint-local/run_joint.py `
  --clip ../research/immich-clip-adaptation/generation-step/accepted-workspace `
  --face ../research/immich-face-automation/agent-trial/workspace `
  --inputs ../research/immich-face-adaptation/inputs `
  --out ../research/immich-joint-local/new-run
```

只运行联合模块的离线单元测试可用 `python -m pytest -q examples/immich-joint-local/test_joint.py`。

## 如何判断结果

脚本创建四个临时容器，使用 Docker 内部网络，不发布宿主机端口。两个生成的服务按原入口启动。网关和保留服务只读挂载本次需要的文件，推理缓存放在临时内存盘。退出时移除本次容器及网络。

- 首批并发提交一条图像搜索请求和一条人脸请求。正常阶段共 11 条，包含文本、无脸、异常输入和混合推理。
- 混合请求使用同一张公开图片。比较原服务返回的两种结果与分开调用两个目标的结果，包括图像尺寸、512 维 CLIP 向量、人脸个数、框、置信度和 512 维人脸特征。向量及分数的最大绝对差限值为 1e-6。已有样例另对照先前保留的官方响应。
- 依次停掉 CLIP 和人脸服务。每次检查停机目标返回 502，另一个目标和混合推理仍正常。根据各请求的唯一查询标记核对网关摘要及三个后端的实际访问日志。
- 全部通过后在 `summary.json` 写入 `LOCAL_PASS`，保留逐项状态、摘要、差异和容器日志。新报告不保存原始人脸向量。

结论仅覆盖本地 HTTP 联调。没有运行完整 Immich Server、BullMQ、云端 Lambda 或性能测试，也没有将联合方案自动生成接入 Agent Team。
