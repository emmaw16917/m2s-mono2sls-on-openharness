# Immich v3.4.2 人脸服务本地拆分

此入口复用 M2S 静态分析、镜像构建、HTTP 分流验收和 Lambda 模拟器。它独立于 CLIP 示例，使用固定的迁移规则和镜像配方。运行时无需模型 API 或 AWS 账户。

## 分流规则

官方服务端的 `MachineLearningRepository.detectFaces()` 在一次 `POST /predict` 中同时提交人脸检测和特征提取。两步共用图片和检测结果，打包成同一份镜像。

- `migration_scope.json` 声明允许迁移的两个任务。`face_policy.py` 进一步要求这两个任务同时存在、都选用 `buffalo_s` 或 `immich-app/buffalo_s`、没有其他任务组。原样保留图片和 `minScore`。
- 混合任务、缺一个任务、其他模型及无法明确分类的请求交给原服务。调用者直接向拆出的入口提交不支持的任务会收到 422。分流后端故障可见，不会静默重试到原服务。
- 原服务对照组和拆分组使用相同版本的官方推理代码和两份权重。对照组直接使用官方 FastAPI 应用。离线环境只带人脸权重，验证保留路径时用健康检查、错误请求，以及附带空 OCR 组的人脸推理。真实的 CLIP 和 OCR 推理仍需要原服务具备相应权重。

## 本地依赖

使用项目的 Python 3.12 环境、Git、Docker 的 Linux amd64 引擎及本仓库已有的 `examples/immich-clip-local` 公共工具。预先将下列文件放在 Git 仓库外，脚本按 `pins.json` 和 M2S 中的 SHA-256 核对。不要把权重、测试原图、原始响应或构建目录提交到仓库。

| 参数 | 内容 |
| --- | --- |
| `--source` | 官方 [Immich v3.4.2](https://github.com/immich-app/immich/tree/v3.4.2) Git 根目录，保留 LICENSE 和原始源文件，使用 LF 换行 |
| `--inputs` | [检测模型](https://huggingface.co/immich-app/buffalo_s/resolve/0ff1751885575e62e084dff70549ce24a11fa5dc/detection/model.onnx) 保存为 `detection.onnx`，[特征模型](https://huggingface.co/immich-app/buffalo_s/resolve/0ff1751885575e62e084dff70549ce24a11fa5dc/recognition/model.onnx) 保存为 `recognition.onnx`，另放 [astronaut.png](https://raw.githubusercontent.com/scikit-image/scikit-image/v0.25.2/skimage/data/astronaut.png) 和 [coffee.png](https://raw.githubusercontent.com/scikit-image/scikit-image/v0.25.2/skimage/data/coffee.png) |
| `--runtime` | 已有的 Linux amd64 `lambda-adapter` v0.9.1 与 `aws-lambda-rie` v1.38 可执行文件 |
| 本地镜像 | `ghcr.io/immich-app/immich-machine-learning:v3.4.2` 需匹配 pins 中的摘要。客户端检查另需 `public.ecr.aws/lambda/nodejs:22-x86_64` |

## 复现

下例在项目父目录用 PowerShell 运行。每轮使用新的工作目录，已完成的任务可单独用 `check` 复核，无需重建镜像。

```powershell
$python = '.\envs\m2s-venv\Scripts\python.exe'
$entry = '.\m2s-mono2sls-on-openharness\examples\immich-face-local'
$root = '.\research\immich-face-adaptation'
$run = Join-Path $root ('run-' + [guid]::NewGuid().ToString('N'))
$params = @('--source', '.\research\immich-v3.4.2', '--inputs', "$root\inputs",
            '--runtime', '.\research\immich-clip-adaptation\completion\runtime', '--workspace', $run)
& $python -X utf8 -B -m pytest -q -p no:cacheprovider "$entry\test_face.py"
if ($LASTEXITCODE -ne 0) { throw '离线测试未通过' }
& $python -X utf8 -B "$entry\run_face.py" all @params
if ($LASTEXITCODE -ne 0) { throw '本地验收未通过' }
& $python -X utf8 -B "$entry\run_face_client.py" @params --output "$run-client"
```

单独复核用 `run_face.py check --workspace <已有工作目录>`。分阶段执行按 `prepare`、`build`、`baseline`、`bound`、`lambda` 排序。前一次 HTTP 记录固定原服务结果，后一次依据冻结结果验证新调用。验收原始数据包含公开样图和特征向量，请勿替换成个人相册。

## 如何读结果

- `verification/face_result.json` 汇总 HTTP 和 Lambda 模拟验收。核对图片尺寸、人脸数量、检测框、分数和每张脸的 512 维特征。空结果也有明确预期。
- 客户端输出目录的 `summary.json` 汇总官方方法调用、真实分流路径及停机检查。Node 仅移除依赖注入和框架导入，关闭定时健康检查，保留官方请求构造和响应解析。
- `output/face/template.yaml` 是人脸函数的 SAM 模板。共享生成器保留原来的内部模板名，派生模板仅更新说明、资源名和输出引用。尚未绑定 ECR 或部署到 AWS。
- 这里验证 ML 服务的人脸检测与特征提取。相册人物聚类、人物命名、数据库、队列、完整 NestJS 服务、Agent 自动选择和云端效果都在本次范围之外。
