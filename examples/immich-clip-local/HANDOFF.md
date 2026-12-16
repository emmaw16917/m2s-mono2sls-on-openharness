# CLIP 局部拆分：本地主线验证

本入口把官方 Immich v3.4.2 的 ML 客户端、现有分流入口和本地 Lambda 连起来。它是独立示例，不修改或启动 M2S 原 Agent 流水线。

```text
官方 MachineLearningRepository 的 encodeImage / encodeText
  → 原有 hybrid_app 分流
      → 纯 CLIP：HTTP 桥 → 官方 RIE → Web Adapter → 官方 CLIP 推理
      → 其他任务：原 ML HTTP 服务
```

HTTP 桥只转换本地模拟器的请求/响应格式，没有模型实现、自动回退、AWS 凭据或云端签名功能。它不是线上 Lambda 网关。真实云端部署应调用已鉴权的 Function URL，而不是 RIE。

## 如何复跑

先用 [README](README.md) 中的 `run_lambda_pipeline.py` 生成并验证 Lambda 工作区。已有工作区可以复用，无需重建镜像、重下模型或重新冻结基线。

另需缓存的 `public.ecr.aws/lambda/nodejs:22-x86_64` 镜像（Node ≥22.14，内含 `/var/lang/bin/node`）。运行时将标签解析为实际镜像 ID 并记录；不自动拉取镜像。Node 用内置 TypeScript 转换器执行固定 SHA256 的官方源文件，无需 npm install。

在项目总文件夹执行，修改 workspace/reference 路径对应自己的已验收产物，output 必须不存在：

```powershell
& '.\envs\m2s-venv\Scripts\python.exe' '.\m2s-mono2sls-on-openharness\examples\immich-clip-local\run_handoff.py' `
  --workspace '.\research\immich-clip-adaptation\completion\actual-run' `
  --source '.\research\immich-v3.4.2' `
  --baseline '.\research\immich-clip-baseline' `
  --reference '.\research\immich-clip-baseline\results\20261210-224743-31904\baseline-results.json' `
  --rie '.\research\immich-clip-adaptation\completion\runtime\aws-lambda-rie' `
  --output '.\research\clip-handoff-new'
```

Lambda/原 ML 容器各限 6 GiB 内存、4 GiB 临时空间，分流/桥/客户端各限 512 MiB 内存，主机需留足可用内存。这些是测试资源上限，不是调优结论。5 个容器均在独立 internal 网络中，不发布主机端口，不允许拉镜像；退出时只删除本轮创建的容器和网络。

本轮发现原本的 2 GiB 临时空间会在“先加载文字、再加载图片模型”时耗尽，因此输出目录另生成 `template.yaml` 和 `handoff-profile.json`，明确把该 CLIP 产物改为 4096 MiB。它们不覆盖原模板、原默认配置或流水线代码；后续部署准备应使用这份修正后的模板。AWS 的实际费用和空间需求仍须实测。

## 验证内容

- 18 个冻结用例：10 个迁移请求必须真的经过 RIE；8 个保留请求走原 ML。逐例比对冻结的原始响应、实际路由日志和桥接字节摘要；向量还要符合已固定官方参照，容差 1e-6。
- 7 组官方客户端调用：3 图片、3 英文、1 中文，比较原 ML 与分流后的向量；检查客户端真实 multipart 字节确实出现在桥接记录中。
- 真实停止本轮 Lambda 容器：CLIP 必须暴露 502，原 ML 健康请求仍返回 200。不能自动回原服务而掩盖迁移失败。
- 在新启动、临时目录为空的 Lambda 中先调用文字、再调用图片，防止只测图片先到而遗漏初始化顺序问题。
- 输入/源码/模型及产物检查保持有效；失败和清理失败都返回非零，旧运行目录不能被覆盖。

`summary.json` 是这次局部验证的摘要；原始响应、官方客户端收发记录、容器日志/配置和清理记录同时保存。`status=PASS` 只在上述检查全部通过后出现，不写原流水线的验收文件。

## 明确边界

官方客户端测试仅移除了 Nest 的注入装饰器/类型导入并提供日志桩，关闭定时健康检查；**没有替换 encodeImage、encodeText、predict、getFormData 的方法体**。它不是完整 NestJS server：上传、数据库、BullMQ、相册检索等全应用业务未启动。

保留路线有真实官方服务错误/混合空任务用例；有效人脸/OCR推理没有加载模型或验证。大图片超出 Lambda 同步事件限制时会报错，不自动改变上传协议。

尚未完成云端 IAM 签名接入、ECR 上传/绑定、AWS 部署与性能实测；也未宣称原 Agent 能自动生成或验收整个 Immich。按照本轮要求，这些工作不通过修改原流水线或放宽门禁来冒充完成。

依据：[Node 22.14 TypeScript 转换器](https://nodejs.org/download/release/v22.14.0/docs/api/module.html#modulestriptypescripttypescode-options)、[Docker 内部网络](https://docs.docker.com/engine/network/)。
