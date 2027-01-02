# airline-booking · A3 发布说明

[部署验收](a3_verify_all.json) · [场景](smoke_functional.json) · [接口](smoke_coverage.json) · [阶段报告](../storage/stage_reports/A3.json)

这是审阅副本。CDK 采用调度端实际使用的模板，运行标识已替换为归档名。保持模拟支付，未启用真实支付。跨进程可见性未通过验证，首次 A3 回归因超时仅通过 8/9，同一套件复验为 9/9。

- 客户端地址由 AIRLINE_BOOKING_A3_CLIENT_IPV4 提供，多个 IPv4 用逗号分隔，仅授权指定地址。配置中保留了读取单个加密参数的限制。需在专用环境重新配置运行标识、参数、访问范围和测试数据。归档没有连接信息或签名密钥。
- [打包清单](bundle-manifest.json) 逐文件列出实际上传包的 SHA-256。除根目录的 [rsi_entry.py](bundle_overlay/rsi_entry.py) 外，其余来自同版单体。打包工具的本机默认路径已移除，--monolith 只应指向按清单准备好的干净目录。
- 验收使用 Stage A 生成的 A2 回归套件。A4 另行执行，结果见 [A4 审阅记录](../eval/masg_baseline/review.json)。未对脱敏副本再次部署。
