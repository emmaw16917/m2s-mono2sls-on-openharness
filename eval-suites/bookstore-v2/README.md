# `bookstore-v2` Frozen Evaluation Suite

来源：`rsi-mono2esls`（已合入 `V6-OPT-4`、`V4-OPT-3/4`、`D-OPT-3`、`bench_driver.py` 与 A2 契约规范）针对 `Mono2Sls-artifacts/mono_benchmark/bookstore` 以 `--no-official-tests`（Track B）独立生成的 `A1 → A2 → A3 → A4` 冻结产物，并完成论文评测前审查与修复。

> [!IMPORTANT]
> **剩余仅两项按需再做（请远程使用者留意）：**
> 1. **Cognito / 自定义信封适配开关**：若待测的商业 Agent 或 baseline 使用了 **Cognito** 或自定义响应信封，请为 `tests/functional/lib/auth.cjs`、`tests/functional/lib/envelope.cjs` 与 `tests/functional/suites/l-core.cjs` 补充适配开关（当前 `auth.cjs` 与 `l-core.cjs` 直调 `/api/auth/{register,login}`，`envelope.cjs` 仅校验裸 JSON）。
> 2. **完整 `M-asg` 论文基线曲线**：论文最终制表前，若需要完整的 `M-asg` 曲线（当前 `eval/masg_baseline/` 仅归档了 `L0 / L1 / L2 / L4`，缺 `L3 / L5 / L6_15x / BURST`，且 L4 为 60s 短窗冷启动/DDB ramp 退化样本），请统一使用本目录 `storage/calibration_report.json` 冻结的绝对到达率，补跑预热稳态 `n=3` 基线。

## 目录结构

- `storage/monolith_profile.json` — 单体静态与探测画像（15 端点，Node.js 22 / DynamoDB 原生 / stateless JWT）
- `storage/workload_profile.json` — 冻结工作负载（12 业务类别 Σw=1.0，4 业务流，2 条 `trigger_pool` 异步 Canary）
- `storage/calibration_report.json` — `M-ref` 容量标定（`R_max = 109.96 rps/节点`、`L0..L6_20x` 绝对到达率、相对 SLO 与异步地板）
- `storage/baseline_spec.json` — `M-asg` 基线主机规格（`m7g.large` arm64 / DynamoDB on-demand / 70% CPU 目标）
- `storage/stage_reports/A{1..4}.json` — 各阶段验收与偏差记录
- `tests/functional/` — 分层黑盒契约测试（`run.cjs`，共 **46 用例 / 15/15 端点**，`L-Core 13` / `L-Sec 11` / `L-Strict 22`）
- `loadtest/prepare_point.py` — 标准化点前渲染器（`--out-dir` 默认写 `loadtest/rendered/`，支持新鲜 JWT、206+ 购物车预造、`trigger_pool`）
- `loadtest/scenarios.template.json` — 速率无关的场景模板（由 `prepare_point.py` 渲染）
- `seed_data/` — 256 本书 / 8 分类 / 140 Zipf 长尾搜索词 / 64 测试账号 + 并发 25 条批删 `reset_seed.py`
- `eval/masg_baseline/` — 黄金 Oracle 验证报告（`functional_golden.json` 45/46 + `functional_golden_lsec.json` 11/11 + `probe_lcore.json` 13/13）与已归档的 `L0/L1/L2/L4` 基线点

## 关键实测参数与已应用修复

| 项目 | 冻结值 / 修复说明 |
|---|---|
| `R_max`（单节点 `m7g.large`） | `109.96 rps`（瓶颈 `cpu`，内存余量 `0.9602`，`R² = 0.9641`） |
| 冻结绝对到达率 (`rps`) | `L0=0.0`, `L1=0.1`, `L2=55.411`, `L3=169.809`, `L4=246.075`, `L5=322.341`, `L6_15x=164.94`, `L6_20x=219.92` |
| 业务结果分母 | `checkout_completion.outcomes_per_request_mix = 0.07`（已从流内比例 `0.39` 修正为全局口径） |
| 异步 Canary 速率 | 两条 bestseller canary 均由 `1.5 / 1.0` 降至 **`0.25 / 0.25 rps`**（消除 Top-20 榜单互相挤出导致的假超时） |
| 异步 SLO 地板 | 所有 `is_async: true` 项补齐 **`max_allowed_async_s = 5.0s`** 与 **`min_async_completion_rate = 0.95`** |
| `L4` 基线退化锚点剔除 | `M-asg` L4 实测 6.5–10.5s（冷启动 + DDB ramp）已记入 `degraded_anchor_overrides`，回退到干净锚点（如 `checkout ref_p99_ms = 290.2 ms` → 预算 `435.3 ms`） |
| `prepare_point.py` 上限放开 | `MAX_CANARY_FIXTURES: 128 → 600`、`MAX_CART_FIXTURES: 240 → 2000`、`book_detail`/`search_discovery` 放开至完整目录（256 / 140） |
| `reset_seed.py` 提速 | 已合入 4 分片并行扫描 + 25 条/批 `batch_write_item` + `UnprocessedItems` 重试 |
| `evaluate_baseline.py` 兼容 | 已支持 `node tests/functional/run.cjs`、解析 `L-Core`/`L-Sec`/`L-Strict` 三档结果、三段 `BURST`、`--min-samples` 与自动分母折算 |

## 快速使用

```powershell
# 1. 只跑功能测试（独立于压测）
node eval-suites/bookstore-v2/tests/functional/run.cjs --base-url <LIVE_URL>

# 2. 通过统一评测器跑干跑核验
python benchmarks/scripts/evaluate_baseline.py `
  --ref-run eval-suites/bookstore-v2 `
  --method drycheck --run-tag dry-bs-v2 --base-url <LIVE_URL> --dry-run

# 3. 正式多点评测
python benchmarks/scripts/evaluate_baseline.py `
  --ref-run eval-suites/bookstore-v2 `
  --method <method> --run-tag <tag> --base-url <LIVE_URL> `
  --stack-names <STACK_NAMES> --points L1,L2,L3,L4,L5,L6_15x,BURST --duration-s 180
```
