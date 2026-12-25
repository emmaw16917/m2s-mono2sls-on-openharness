# Paper Evaluation Frozen Test Suites (`feat/eval-suites`)

本分支专门归档各应用经过校准、修复与脱敏后的**冻结论文评测套件**（脱离 `rsi-mono2esls/runs/` 临时目录，不含 `coord/`、`node_modules/`、`cdk.out/`、`loadtest/rendered/` 实时 JWT 等运行期垃圾），供统一黑盒评测 **我方流水线产物 / 商业 Agent 产物 / Baseline 工作产物** 使用。

## 已收录套件

| 套件 | 应用 | 功能测试 | 压测工作负载 | 校准 `R_max` | 状态 |
|---|---|---|---|---:|---|
| [`bookstore-v2/`](bookstore-v2/) | `bookstore` (Node 22 / DynamoDB) | `tests/functional/run.cjs`（46 用例，15/15 端点，分 `L-Core`/`L-Sec`/`L-Strict` 三档） | 12 类（Σw=1.0），256 本书，140 Zipf 长尾词，2 条低频异步 Canary（`trigger_pool`） | `109.96 rps/节点` | ✅ 已冻结（有 2 项按需后续项，见下） |

## 统一评测入口

使用仓库内 [benchmarks/scripts/evaluate_baseline.py](../benchmarks/scripts/evaluate_baseline.py)（本分支已包含支持 `run.cjs`、三档分项解析、三段 `BURST`、`--out-dir`、`outcomes_per_request_mix` 自动全局折算的最新版）：

```powershell
# 预演检查（不打真实 AWS）
python benchmarks/scripts/evaluate_baseline.py `
  --ref-run eval-suites/bookstore-v2 `
  --method <ours|agent-base|agent-perf|mono2sls> `
  --run-tag <tag> --base-url <LIVE_URL> --dry-run

# 正式评测（自动跑功能门禁 + 开环压测 + 并发 Canary + CloudWatch 账单）
python benchmarks/scripts/evaluate_baseline.py `
  --ref-run eval-suites/bookstore-v2 `
  --method <method> --run-tag <tag> --base-url <LIVE_URL> `
  --stack-names <CFN_STACK_1,CFN_STACK_2> `
  --points L0,L1,L2,L3,L4,L5,L6_15x,BURST --duration-s 180
```

## 致远程协作者：剩余两项按需待办

1. **跨实现适配开关（按需）**：若待测的商业 Agent / baseline 使用了 **Amazon Cognito** 或自定义响应信封，需再给 `bookstore-v2/tests/functional/lib/auth.cjs`、`lib/envelope.cjs` 与 `suites/l-core.cjs` 补充适配开关（当前 `auth.cjs` / `l-core.cjs` 仍直调 `/api/auth/{register,login}`，`envelope.cjs` 仅校验裸 JSON）。
2. **完整 `M-asg` 论文基线曲线（制表前）**：当前 `bookstore-v2/eval/masg_baseline/` 仅归档了 `L0 / L1 / L2 / L4`（其中 L4 实测受冷启动与 DynamoDB ramp 影响，已在 `calibration_report.json` 剔除并回退锚点）。论文最终制表前，若需要完整的 `M-asg` 曲线（补齐 `L3 / L5 / L6_15x / BURST` 并做预热稳态 `n=3`），请统一使用 `bookstore-v2/storage/calibration_report.json` 中冻结的绝对到达率补跑一次基线。

## 约定

- 新增其他应用冻结套件时，统一放在 `eval-suites/<app>-v<N>/` 下，只提交 `storage/`、`tests/functional/`、`loadtest/`（不含 `rendered/`）、`seed_data/` 与脱敏 `eval/masg_baseline/`。
- 提交前确认不包含实时 JWT、AWS 凭据、`node_modules/`、`cdk.out/` 或大体积 `.zip` 包。
