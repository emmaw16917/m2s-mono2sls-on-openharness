# rsi-mono2esls

**单体 → 混合架构迁移与自我改进（RSI）流水线**（基于 OpenHarness 运行时与确定性 v3 编排器）。

完整实现 [`docs-workspace/hybrid-migration-pipeline-design.md`](../docs-workspace/hybrid-migration-pipeline-design.md) 中的 **A–E 全流程**：

1. **Stage A（理解与基线）**：`A1` 单体静态分析 + 轻量探测 → `A2` 功能测试、冻结请求混合比、业务结果单位、种子快照与 k6 开环脚本 → `A3` S-b 规格选择与 `M-asg` 部署 → `A4` `M-ref` 容量标定（内存 `<20%` 自动回退 `A3`）与 `M-asg` 全量 `L0–L6 + 突发` 基线归档。
2. **Stage B（架构决策与推荐）**：`B1` 4 步定性收敛划边界（技术角色标签）→ `B2` 确定性硬约束门（`H1–H10 / C1–C7`）+ 100 条半结构化 Seed 驱动的 Top-k 推荐 → `B3` 工作负载级唯一入口、网络边界与 `H7` 认证承载 → `B4` 5 类全局冲突校验、一阶 `F_n/v_n` 优势区间预判与 `d_arch_candidates`。
3. **Stage C（实现与功能门槛）**：`C1` Monorepo + 按需打包重构（统一初始默认档位）→ `C2` AWS CDK TypeScript 独立全栈部署（含部署前静态合规校验）→ `C3` A2 全量功能门槛（超 3 轮或架构硬阻塞自动回退 `B4` 并记 O6）。
4. **Stage D（对称调优与架构回溯）**：
   - 主方案 `v0` 执行 `E_INIT_v0`（`v0-init`）→ `D_LOCAL_v0`（最多 5 轮、连续 2 轮早停，产出 `v0-tuned`）；
   - 触发 `D-arch` 时，在 `br` 任务板上为每个替代架构/H5 数据层替换变体 `v{k}`（最多 2 个）动态挂载**完全对称的子流水线** `C1_v{k} → C2_v{k} → C3_v{k} → E_INIT_v{k} → D_LOCAL_v{k} → TEARDOWN_v{k}`；
   - `SELECT_WINNER` 严格基于 **`tuned vs tuned`** 公平选出唯一胜出分支进入全量评估，并保留 `init vs init` 构成 2×2 四象限消融矩阵。
5. **Stage E（全量对比评估与自动清理）**：`E_FULL`（`E1–E4`）跑全量 `L0–L6 + 突发` 三层指标（Q3.6）、实测用量 × H8 公开单价（Q2 计入/单列）、Q3.5 按实测用量占比分摊（强制校验和 = 100%）及拐点 `R*/u*/ρ*/N*` → `E5` 输出 `evaluation_report.md`（含 O7 三层验收与四象限消融表）、写回 O6 实测台账、强制执行 `cdk destroy` 并巡检零残留计费资源。

## 快速开始

### 单体基线标准命令（只跑 A1 → A4）

在仓库根目录打开 PowerShell，激活已安装流水线依赖的环境。确认 AWS 凭据和区域正确，A3、A4 会部署资源并实测，可能产生费用。以下示例使用当前检出的源码，每次运行分配独立工作区。

```powershell
$app = "ecommerce"  # 跑 Linkding 时改为 "linkding"
$root = (Get-Location).Path
$env:PYTHONPATH = Join-Path $root "rsi-mono2esls\src"
$monolith = (Resolve-Path "Mono2Sls-artifacts\mono_benchmark\$app").Path
$ws = Join-Path $root "rsi-mono2esls\runs\$app-$(Get-Date -Format yyyyMMdd-HHmmss)-a"
Write-Host "Workspace: $ws"

python -m rsi_mono2esls run `
  --ws "$ws" `
  --monolith "$monolith" `
  --eval-profile adaptive `
  --stop-after A4 `
  --no-official-tests `
  --mode benchmark
```

`--mode benchmark` 选择基准实验模式，`--eval-profile adaptive` 使用自适应评估协议。`--no-official-tests` 隔离官方测试，A2 仍会根据单体源码生成端到端测试。`--stop-after A4` 在基线归档后停止，不进入 B–E。结束后请核查 AWS 资源是否已清理。

查看进度可执行 `python -m rsi_mono2esls status --ws "$ws"`。在另一终端中将 `$ws` 设为启动时打印的路径。

### 离线验证与全流程运行

```powershell
# 运行全套离线单元测试与假 worker 端到端闭环验证
pytest D:\Emma\MyLab\Mono2SLs\rsi-mono2esls\tests -v

# 校验 6 份 100 条 Seed 先验库与版本戳
python -m rsi_mono2esls validate-seeds

# 启动流水线（--mode benchmark | user）
python -m rsi_mono2esls run --ws D:\runs\app-01 --monolith D:\apps\my-monolith --mode benchmark
python -m rsi_mono2esls status --ws D:\runs\app-01
```
