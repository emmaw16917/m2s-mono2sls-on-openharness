# Immich CLIP 本地镜像

这是第 3 步的**本地运行配方**，基于官方 Immich v3.4.2 CPU 镜像和源码。它验证 CLIP 代码、权重、初始化和临时缓存能一起装进镜像；不是流水线自动生成的结果，也还不是可直接部署的 Lambda 镜像。

- 固定模型：`ViT-B-32__openai`；版本、镜像摘要、10 个原始文件哈希见 `pins.json`。
- 原始权重约 606 MB；只从已经下载的基线目录读取。不下载模型、不安装依赖、不调用大模型或 AWS。
- 官方推理、参数校验、图片预处理及向量序列化保持原样。复制的是固定版本官方源码；仍包含官方其他模块，但此入口拒绝人脸、OCR、混合任务和未打包的模型，避免执行这些任务。
- 镜像内提供 `GET /ping` 和 `POST /predict`。后者沿用 multipart `entries`、`image`、`text`，返回的 `clip` 是 JSON 字符串。
- 根目录只读，以普通用户运行。启动时将原始模型复制到新容器的 `/tmp`，优化图由当前 CPU 重新生成；不挂载宿主机源码或模型缓存。
- `MACHINE_LEARNING_MODEL_REVISION=main` 是该官方版本选择旧图处理路径的开关；实际字节由固定提交和 SHA256 锁定，且 Hugging Face 离线，不会跟随远程 main 更新。

## 准备

需要正在运行的 Docker Linux engine（启用 containerd 镜像存储，支持 Buildx OCI layout；本机 Docker 29.4.3 已验证）、Python 3.11+（无需安装额外包），以及此前已下载的官方源码、CPU 镜像、模型和基线测试材料。本配方目前限定 **linux/amd64、单进程、上述模型**。

从本项目外层工作文件夹运行（按实际位置调整变量）：

```powershell
$py = '.\envs\m2s-venv\Scripts\python.exe'
$recipe = '.\m2s-mono2sls-on-openharness\examples\immich-clip-local\local_image.py'
$baseline = '.\research\immich-clip-baseline'
$source = '.\research\immich-v3.4.2'
$reference = "$baseline\results\20261210-224743-31904\baseline-results.json"

# work-dir 每次使用一个新目录，避免覆盖已有证据。
& $py $recipe build --source $source --baseline $baseline --work-dir '.\research\clip-build'
& $py $recipe test --baseline $baseline --reference $reference --work-dir '.\research\clip-test'
```

构建把已缓存的固定基础镜像临时导出为本地 OCI 文件，再让当前 Docker 引擎从这些文件构建（无注册表镜像来源）。Dockerfile 没有安装步骤；导出不支持或指纹不符就报错，不联网回退。实现依据：[Docker 的本地 OCI build context](https://docs.docker.com/reference/cli/docker/buildx/build/#additional-build-contexts---build-context)。测试启动两个全新容器，每个断网、4 CPU、6 GiB 内存上限、2 GiB 临时空间；机器需留出相应资源。测试材料挂载只包含图片、配置和参照向量，**没有源服务代码和模型**。

测试配置、7 个病例、512 维、1e-6 容差及指定官方参照文件的哈希都固定在 pins.json；减少病例或放宽容差会报错。

输出目录保存构建输入哈希、镜像 ID、原始响应、日志及结果。退出前只删除本次创建的容器和唯一构建临时目录；保留镜像和证据。发生错误返回非零状态，检查日志，不要把失败当作验收通过。

## 手动启动与调用

下面端口仅发布到本机；与断网测试不同，这个交互运行使用 Docker 默认网络。模型仍处于离线模式。若本机 3003 被占用，可把前一个端口改成 3004。

```powershell
docker run --rm --pull=never --name m2s-clip-manual --read-only --cpus=4 --memory=6g --tmpfs /tmp:rw,nosuid,size=2g,mode=1777 -p 127.0.0.1:3003:3003 m2s-immich-clip:local-v3.4.2
```

另开终端，先检查 `http://127.0.0.1:3003/ping`，再发请求，例如 Python：

```python
import json
import requests

response = requests.post("http://127.0.0.1:3003/predict", data={
    "entries": json.dumps({"clip": {"textual": {"modelName": "ViT-B-32__openai"}}}),
    "text": "a photo of a cat",
}, timeout=180)
response.raise_for_status()
print(len(json.loads(response.json()["clip"])))  # 512
```

停止：原终端 Ctrl+C，或 `docker stop m2s-clip-manual`。

## 当前验证的含义

单元检查运行：`python -m pytest examples/immich-clip-local/test_local_image.py -q`。

真实镜像测试对 3 张图片、3 条对应英文和 1 条中文，各请求两次，与已保存官方向量逐项比较（本机容差 1e-6）。检查错误输入及不属于该目标的任务。它是本地打包一致性检查，不是完整测试集，更不是云端性能结论。

**还没做：** 完整 Immich 接入、M2S 自动镜像生成、正式流水线的 multipart/向量裁判、Lambda runtime 接口与 AWS 部署。下面的本地分流模式已能把非 CLIP 请求交回原服务，但尚不能据此替换正式 Immich 的 ML 地址。旧应用的 M2S 功能、阶段及部分迁移验收门禁没有修改。


## 第 4 步：本地分流与对照检查

现在可启动三个临时容器：纯 CLIP 目标、未加 CLIP 限制的官方服务、同一 HTTP 分流入口。分流复用当前框架的 `coord/packages.py::request_destination` 和 `migration_scope.json`，模型推理仍用官方实现。

```powershell
& $py $recipe hybrid-test --baseline $baseline --reference $reference --work-dir '.\research\clip-hybrid-test'
```

需先用本版配方构建镜像。该命令不要求宿主机安装 FastAPI：分流单元检查使用镜像已有的依赖。容器在本次创建的 Docker `--internal` 网络内通信，没有外网出口，不开放本机端口。测试结束后清理这三个容器和本次网络，保存日志、网络/容器配置和原始响应。

- 纯 CLIP 请求进入新目标；人脸、OCR、混合请求以及选择字段无法明确解析的请求保持原始 body/query，交回官方服务。不会把一次混合请求拆成两次调用。
- 保留端到端请求/响应头和重复响应头，仅移除逐跳连接头。保留后端状态，不跟随重定向，不在 CLIP 后端失败时自动改投原服务。
- `route-evidence.json` 对照每个请求的期望去向、实际路由日志、输入/输出 SHA256，避免只测直连目标却误报分流通过。
- 固定 7 个图片/文字输入仍与官方基线比较；另验证可空 encoder、包含空 OCR 组的 CLIP 请求、非法参数和健康端点。
- 有效的人脸/OCR/混合请求通过本机 HTTP 回显后端检查原始字节完整转发；真实官方服务只验证无需下载人脸/OCR 模型的请求。**没有验证人脸/OCR 推理结果**。

分流入口为 `hybrid_app:configured_app --factory`，读取 `M2S_CLIP_URL` / `M2S_RETAINED_URL` 两个后端 origin。默认镜像启动命令仍是原来的 CLIP 入口；分流模式由测试命令显式启动。原官方服务模式为 `clip_runtime:official_app --factory`，与 CLIP 限制入口在不同进程中运行，避免限制污染原服务。

`hybrid-test` 的 passed 只表示这组本地 HTTP 分流与向量对照通过，不是正式 J1/J2/J3、覆盖率、故障注入或云端性能验收；M2S 原有部分迁移门禁仍然保留。


当前本地入口沿用框架支持的七种 HTTP 方法：GET、POST、PUT、PATCH、DELETE、HEAD、OPTIONS；其他方法尚未透传。上传表单须收到完整结束事件才可选入迁移目标，截断或含重复选择字段的请求交回原服务。分流容器的健康探针检查 3004 端口，测试要求三个容器均报告 healthy。

## 接入正式本地验收入口

以下准备操作使用已下载的官方基线和已构建的本地镜像，不联网、不推理、不覆盖已有工作区。路径在项目总文件夹中执行：

```powershell
$py = '.\envs\m2s-venv\Scripts\python.exe'
& $py '.\m2s-mono2sls-on-openharness\examples\immich-clip-local\prepare_acceptance.py' `
  --workspace '.\research\clip-formal-workspace' `
  --baseline '.\research\immich-clip-baseline' `
  --reference '.\research\immich-clip-baseline\results\20261210-224743-31904\baseline-results.json'
```

将 M2S 工具的工作区设为上面的目录，然后调用 `run_judge(mode="local-hybrid")`。该模式实际运行 3 个本地容器，镜像不重建、不拉取，约需留出 13 GiB 内存上限。18 个固定入口请求包括图片/中英文文本、空槽、混合任务、参数错误和健康接口；每个请求另与原服务直连对照，9 个成功向量额外对照官方固定基线。有效 OCR/人脸识别推理并未覆盖。

查看 `verification/verdict_local_hybrid.json`，code/final 的 MS2L 会读取并重验它。只有本地分流与向量验收通过，**不代表完整迁移通过**：这个最小验收工作区没有分析报告、蓝图、SAM 部署产物及冻结的 V2 裁判，所以整体门禁仍会报未完成项。旧的 `hybrid-test` 和 CLIP 直连测试仍可使用。

若输入、镜像配置或框架改变，旧结果会失效，需重新运行验收。不要把旧摘要的 `passed` 复制过去，也不要更改测试容差或少跑用例以通过。

## 从官方源码执行免费的本地产物链路

以下命令在项目总文件夹执行；工作区必须是新目录，基础镜像、官方源码、原始模型及参考向量均须已在本机准备好：

```powershell
& '.\envs\m2s-venv\Scripts\python.exe' '.\m2s-mono2sls-on-openharness\examples\immich-clip-local\run_pipeline.py' `
  --workspace '.\research\clip-artifact-run' `
  --source '.\research\immich-v3.4.2' `
  --baseline '.\research\immich-clip-baseline' `
  --reference '.\research\immich-clip-baseline\results\20261210-224743-31904\baseline-results.json'
```

依次完成：固定输入核对 → 源码静态分析 → 通用工具生成构建上下文 → 本地离线构建 → 自动生成分流 Compose 和验收配置 → 正式 `run_judge(local-hybrid)`。日志 `verification/local_pipeline.json` 只代表这条本地配方链路；业务规则标注、原 Agent DAG 的镜像任务、SAM/Lambda 适配与 AWS 部署仍未通过。

输出上下文保留源码、原始权重、作用域和运行入口，可检查/重建；Compose 默认不发布宿主机端口、禁止拉镜像，使用 internal 网络。原脚本和原镜像标签不被覆盖。本轮镜像使用独立 `m2s-artifact:<run-id>` 标签，测试容器/网络由裁判清理。不要将本地 HTTP 镜像当作已经适配 Lambda Runtime API 的产物。


## Lambda 镜像与冻结验收的免费链路

`run_lambda_pipeline.py` 在上面的本地配方链路后增加 AWS Lambda Web Adapter、SAM Image 模板、冻结用例后的重新验收，以及官方 RIE 的 Lambda 事件协议验证。它不是 `coord v2-split` 的真实 Agent 整跑，也不部署 AWS。

另需先从官方获得固定版本的两个文件，保存到项目总文件夹内：

- Web Adapter v0.9.1：`public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1` 的 `/lambda-adapter`。本轮 x86_64 二进制 SHA256：`f4c9748d551878ddd4e612457bb23b869e0a47a53d14e66ed6cab1fd1f797699`。
- RIE v1.38：`https://github.com/aws/aws-lambda-runtime-interface-emulator/releases/download/v1.38/aws-lambda-rie`。本轮 SHA256：`5ccd1df155e92aa3eb055e60fba492afdebf424626a7983b13a39aa5c2b71616`。

命令在项目总文件夹运行；沿用已有官方源码、原始模型和基线，使用**新的 workspace**：

```powershell
& '.\envs\m2s-venv\Scripts\python.exe' '.\m2s-mono2sls-on-openharness\examples\immich-clip-local\run_lambda_pipeline.py' `
  --workspace '.\research\clip-lambda-new-run' `
  --source '.\research\immich-v3.4.2' `
  --baseline '.\research\immich-clip-baseline' `
  --reference '.\research\immich-clip-baseline\results\20261210-224743-31904\baseline-results.json' `
  --adapter '.\research\immich-clip-adaptation\completion\runtime\lambda-adapter' `
  --adapter-sha256 'f4c9748d551878ddd4e612457bb23b869e0a47a53d14e66ed6cab1fd1f797699' `
  --rie '.\research\immich-clip-adaptation\completion\runtime\aws-lambda-rie' `
  --rie-sha256 '5ccd1df155e92aa3eb055e60fba492afdebf424626a7983b13a39aa5c2b71616'
```

产物为 `output/lambda/template.yaml`、原 `output/images/` 上下文及镜像；结果在 `verification/local_lambda_pipeline.json`。HCF 重验冻结契约，LIMG 重验镜像/SAM绑定，LRIE 重验本地 Lambda 协议证据。原 J6/V2/MS2 和现有 SAM worker 门槛保持不变。实现 Agent 无权调用独立操作员的冻结、模板生成及 RIE 工具。

冻结的是 cases/scope/分析事实/基线证据；候选实现可以继续改，但必须重新构建并重新验收。冻结之后删用例、放宽容差、复用旧收据都会失败。明确调用操作员的 refreeze=True 会在同一把锁下重新跑本地基线；失败时保持阻断，成功后仍需新的绑定验收。这个合同不自动产生业务规则、故障注入或行覆盖率。

模板只表示迁移的 HTTP 服务：x86_64、6144 MB 内存、2048 MB /tmp、120 秒超时、预留并发 1，属于尚未经 AWS 调优的测试配置。Function URL 强制 AWS_IAM；部署时须提供同区 ECR 的 **manifest digest URI**，并核对其 image config ID 与本地镜像ID一致，不能直接把本地 ID 拼成远程 digest。调用方须用 SigV4 并具有两项 Lambda 调用权限；本地分流示例当前没有云端签名调用链路。

RIE只模拟运行协议，不验证IAM、云端冷启动、账户配额或费用。本轮小图/文本用例不代表任意大图可用：同步请求/响应各受6 MiB限制，base64和事件外壳也占空间。保留端的人脸/OCR推理、完整Immich接入、旧Agent整链及AWS性能仍需单独完成，不得拿本地PASS当作这些项目已通过。

实现依据：[Web Adapter v0.9.1](https://github.com/aws/aws-lambda-web-adapter/tree/v0.9.1)、[RIE v1.38](https://github.com/aws/aws-lambda-runtime-interface-emulator/tree/v1.38)、[Function URL鉴权](https://docs.aws.amazon.com/lambda/latest/dg/urls-auth.html)、[Lambda配额](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)。
