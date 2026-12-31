# Healthchecks 独立功能评测 · R2.3

此目录归档冻结的 held-out 功能测试。目录版本 v1 表示本应用在此处的首次归档。它与 Stage A 回归集分开管理，不含负载、部署资源或评测结果。

## 仅供独立评测人员

- 先锁定各参评方法的代码、部署与配置。请通过独立受控渠道获取口令，禁止在仓库、工单、聊天记录或 CI 日志中发布口令、解密内容与测试反馈。
- 在与迁移端、C3 及开发环境隔离的专用账户中，复制 `healthchecks-R2.3.tar.gpg` 至受限空目录。不要在公开仓库工作树内解密。校验密文后，使用 GnuPG 交互输入口令。
- 仅在授权的全新、可销毁实例上运行。解密目录内的 `RUN-healthchecks.md` 提供配置和命令。运行器需要 Python 3.12，依赖见 `requirements-runner.txt`。密文不由常规回归任务直接执行。

在专属空目录中执行以下命令。先将文件摘要与本页末尾的值比对，若不匹配立即停止。

```sh
gpg --output healthchecks-R2.3.tar --decrypt healthchecks-R2.3.tar.gpg
tar -xf healthchecks-R2.3.tar
```

使用 `manifest-healthchecks.json` 核对文件摘要。三款应用一起评测时，在同一个受限目录解开同版的三个包，共用的计分、汇总及依赖文件内容相同。运行后按团队规则保存受限证据并清理临时副本。

密文 SHA-256 为 `cac69f112b2ab99fcfab62d8a1bfaaf5125197ca3d40167edcbb30039f0c7914`。
