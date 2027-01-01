# Paper Evaluation Frozen Test Suites & Monolith Archive (`feat/eval-suites`)

本分支归档论文实验使用的**原生单体源码**、**跨应用功能等价性测试套件**与**冻结压测/评估套件**，供统一黑盒评测 **我方流水线 (`rsi-mono2esls`) / 商业 Agent / Baseline** 使用。

---

## 1. 归档单体源码 (`Mono2Sls-artifacts/mono_benchmark/`)

| 应用 | 类别 | 技术栈 | 路径 |
| --- | --- | --- | --- |
| `airline-booking` | Mono2Sls | Python / Flask + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/airline-booking/`](../Mono2Sls-artifacts/mono_benchmark/airline-booking/) |
| `bookstore` | Mono2Sls | Node / Express + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/bookstore/`](../Mono2Sls-artifacts/mono_benchmark/bookstore/) |
| `coffee` | Mono2Sls | Node / Express + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/coffee/`](../Mono2Sls-artifacts/mono_benchmark/coffee/) |
| `ecommerce` | Mono2Sls | Python / Flask + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/ecommerce/`](../Mono2Sls-artifacts/mono_benchmark/ecommerce/) |
| `shopping-cart` | Mono2Sls | Python / Flask + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/shopping-cart/`](../Mono2Sls-artifacts/mono_benchmark/shopping-cart/) |
| `todo` | Mono2Sls | Node / Express + DynamoDB | [`Mono2Sls-artifacts/mono_benchmark/todo/`](../Mono2Sls-artifacts/mono_benchmark/todo/) |
| `healthchecks` | Native OSS | Python / Django | [`Mono2Sls-artifacts/mono_benchmark/healthchecks/`](../Mono2Sls-artifacts/mono_benchmark/healthchecks/) |
| `kutt` | Native OSS | Node / Express | [`Mono2Sls-artifacts/mono_benchmark/kutt/`](../Mono2Sls-artifacts/mono_benchmark/kutt/) |
| `linkding` | Native OSS | Python / Django | [`Mono2Sls-artifacts/mono_benchmark/linkding/`](../Mono2Sls-artifacts/mono_benchmark/linkding/) |

*(注：`Mono2Sls-artifacts/mono_benchmark/acmeair/` 为历史参考应用，暂保留原处。)*

---

## 2. 功能等价性与压测评估套件

### 2.1 6 个 Mono2Sls 应用 E2E 等价性套件（已加固，源单体 100% PASS）

统一规范与归一化边界见 [`Mono2Sls-artifacts/tests/E2E_EQUIVALENCE_PROTOCOL.md`](../Mono2Sls-artifacts/tests/E2E_EQUIVALENCE_PROTOCOL.md)。

| 应用 | 套件路径 | 业务端点 | `functional` 用例（排除 `AUTH-*`） | 关键特性 |
| --- | --- | ---: | ---: | --- |
| `airline-booking` | [`e2e-test-suite-airline-booking/`](../Mono2Sls-artifacts/tests/e2e-test-suite-airline-booking/) | 14 | 35 | `L-Core`/`L-Sec`/`L-Async`/并发订座 `ROB-05` |
| `bookstore` | [`e2e-test-suite-bookstore/`](../Mono2Sls-artifacts/tests/e2e-test-suite-bookstore/) | 11 | 28 | `L-Core`/`L-Sec`/`L-Strict`/`L-Async`/并发加购 `ROB-05` |
| `coffee` | [`e2e-test-suite-coffee/`](../Mono2Sls-artifacts/tests/e2e-test-suite-coffee/) | 11 | 31 | `L-Core`/`L-Sec`/`L-Strict`/`L-Async`/QR 扣减 |
| `ecommerce` | [`e2e-test-suite-ecommerce/`](../Mono2Sls-artifacts/tests/e2e-test-suite-ecommerce/) | 26 | 44 | `L-Core`/`L-Sec`/`L-Strict`/`L-Async`/`payment-3p`/海外运费 |
| `shopping-cart` | [`e2e-test-suite-shopping-cart/`](../Mono2Sls-artifacts/tests/e2e-test-suite-shopping-cart/) | 8 | 24 | `L-Core`/`L-Sec`/`L-Strict`/合并迁移/并发加购 `ROB-04` |
| `todo` | [`e2e-test-suite-todo/`](../Mono2Sls-artifacts/tests/e2e-test-suite-todo/) | 6 | 21 | `L-Core`/`L-Sec`/`L-Strict`/读写删隔离/并发创建 `ROB-12a` |

运行任一套件时推荐开启 `STRICT_COVERAGE=1`（存在未覆盖业务端点即返回非零退出码）：

```powershell
$env:TARGET = "<target_config_name>"
$env:STRICT_COVERAGE = "1"
npm test
```

### 2.2 `eval-suites/` 冻结套件与加密 Held-Out 套件

| 套件 | 应用 | 类型 | 说明 | 状态 |
| --- | --- | --- | --- | --- |
| [`bookstore-v2/`](bookstore-v2/) | `bookstore` (Node 22 / DynamoDB) | Stage A 冻结回归 + 压测 | `tests/functional/run.cjs`（46 用例，15/15 端点，`L-Core`/`L-Sec`/`L-Strict`），12 类负载，2 条异步 Canary，校准 `R_max = 109.96 rps/节点` | ✅ 已冻结 |
| [`healthchecks-v1/`](healthchecks-v1/tests/functional/README.md) | `healthchecks` (Python / Django) | **Held-out 加密功能套件** | R2.3 `healthchecks-R2.3.tar.gpg`（独立评测人员隔离解密运行，Python 3.12） | 🔒 加密归档 |
| [`kutt-v1/`](kutt-v1/tests/functional/README.md) | `kutt` (Node / Express) | **Held-out 加密功能套件** | R2.3 `kutt-R2.3.tar.gpg`（独立评测人员隔离解密运行，Python 3.12） | 🔒 加密归档 |
| [`linkding-v1/`](linkding-v1/tests/functional/README.md) | `linkding` (Python / Django) | **Held-out 加密功能套件** | R2.3 `linkding-R2.3.tar.gpg`（独立评测人员隔离解密运行，Python 3.12） | 🔒 加密归档 |

---

## 3. 统一评测入口

使用仓库内 [`benchmarks/scripts/evaluate_baseline.py`](../benchmarks/scripts/evaluate_baseline.py)：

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

## 4. 致远程协作者：按需待办与约定

1. **跨实现适配开关（按需）**：若待测方案使用了 Amazon Cognito 或自定义响应信封，需为 `bookstore-v2/tests/functional/lib/{auth,envelope}.cjs` 与 `suites/l-core.cjs` 补适配开关。
2. **完整 `M-asg` 论文基线曲线（制表前）**：`bookstore-v2/eval/masg_baseline/` 目前仅归档 `L0 / L1 / L2 / L4`，制表前需按 `calibration_report.json` 补跑稳态 `n=3` 全点位。
3. **Held-out 隔离原则**：`{healthchecks,kutt,linkding}-v1/*.tar.gpg` 的口令禁止写入仓库、工单、聊天或 CI 日志，仅在隔离评测账户中解密运行。
4. **归档规范**：新增冻结套件统一放 `eval-suites/<app>-v<N>/`；提交前确认不含实时 JWT、AWS 凭据、`node_modules/`、`cdk.out/` 或大体积 `.zip` 包。
