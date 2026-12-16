# Immich v3.4.2 应用联调

这个独立示例验证从上传、后台处理到智能搜索和人物列表的真实业务链路。它使用上一阶段模型生成并通过验收的联合网关，不会调用新的模型任务或 AWS。服务通过两个 Docker 内部网络连接。应用只配置一个 ML 地址，只有网关同时连接应用与推理网络。不会对宿主机发布端口。

## 前提

- 使用项目 Python 3.12 环境、Docker Desktop 的 Linux 引擎和独立的新结果目录。此次验证使用 linux/amd64。
- 保留第四步的模型工作区及其引用的官方源码、CLIP 与人脸工作区、权重、样例和镜像。入口首先只读核对这些结果。默认规则模式的工作区不能代替本示例所需的模型实跑记录。
- 本地需有 Immich Server v3.4.2、Immich 官方 PostgreSQL 14 向量数据库和 Valkey 9。具体镜像引用及摘要见 run_app.py 中的 IMAGES 与 SERVER_ID。运行时禁止自动拉取。
- 实验只使用已核对摘要的公开样例 chelsea.png、coffee.png 和 astronaut.png。账号、原始上传和数据库都是临时的。输入目录应保留原路径。

## 运行与复核

在仓库根目录运行。生成新结果时传入模型工作区。

```powershell
$env:M2S_AWS = '0'
$python = '../envs/m2s-venv/Scripts/python.exe'
$ws = '../research/immich-joint-automation/model-run/workspace'
$out = '../research/immich-app-local/run-' + [guid]::NewGuid().ToString('N')
& $python -X utf8 -B examples/immich-app-local/run_app.py --workspace $ws --out $out
if ($LASTEXITCODE -ne 0) { throw '请查看本轮结果目录和终端错误' }
```

仅复核已有证据时省略 `--workspace`。以下命令不会启动容器。

```powershell
& $python -X utf8 -B examples/immich-app-local/run_app.py --out ../research/immich-app-local/verified
```

仅运行本示例单元测试可执行 `python -m pytest -q examples/immich-app-local/test_app.py`。

## 验收内容

1. 临时实例提供 Web 首页和版本接口。创建测试管理员、登录、核对生效的 ML 地址与模型配置。通过 Immich API 上传三张图片。
2. 等待元数据、缩略图、智能搜索、人脸检测和人脸识别队列恢复并连续空闲。新库地理数据初始化时允许等待，存在失败任务或超时即停止。
3. 下载原图比对摘要，解码缩略图与预览图，核对人脸框、人物关联与头像。用三条英文描述查询智能搜索，逐一检查首个结果的资源 ID。
4. 从 PostgreSQL 只读核对资源、缩略图、预览图、两类 512 维向量与人脸记录。核对网关代码与路由摘要，以及三路后端的预测请求计数。清理本轮临时容器与网络后写入 summary.json。

`api.json` 保存应用侧检查数据，`database.json` 保存汇总计数，日志只保留必要的路由与 HTTP 记录。已有证据复核会校验摘要与业务条件，不重新部署。

## 范围

沿用 ViT-B-32__openai 和 buffalo_s。仅为这个三图实验，将服务端人脸聚类门槛 minFaces 与临时用户的未命名人物显示门槛 minimumFaces 分别设为 1，保留检测分数阈值 0.7。临时实例关闭 OCR、地图、反向地理编码和版本检查。该测试验证单张人脸的关联，未评估多人聚类、OCR、浏览器交互、云端部署和性能。
