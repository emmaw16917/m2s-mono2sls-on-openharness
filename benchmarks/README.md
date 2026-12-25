# Isolated Baseline Runner & Unified Evaluator (`Agent-Base` / `Agent-Perf`)

本目录用于公平、隔离地运行论文对比基线（`Agent-Base`、`Agent-Perf` 及外部工具如 `Mono2SLS`），并在部署完成后使用**同一份冻结评测尺子**（同 Region 开环压测 + 并发异步 Canary + CloudWatch/REPORT 真实账单 + 相对 SLO + 拐点求解）进行统一黑盒评测。

## 目录结构

```text
benchmarks/
├── prompts/
│   ├── agent_base.md          # Agent-Base 模板：无负载提示、无调优要求，仅要求功能等价迁移与部署
│   └── agent_perf.md          # Agent-Perf 模板（强基线）：给宏观业务流量形态 + 允许真实 AWS 压测调优
├── scripts/
│   ├── setup_baseline.py      # 一键初始化物理隔离工作区 + 锁定版 OpenHarness settings.json + 启动脚本
│   ├── evaluate_baseline.py   # 统一黑盒评测脚本（复用指定冻结 run 的 tests/functional + loadtest + calibration）
│   └── test_baselines_harness.py
├── isolated/                  # 已生成的隔离运行工作区（也可通过 --dest 放到 D:\Benchmarks）
│   ├── agent-base-ecommerce/
│   └── agent-perf-ecommerce/
└── results/                   # 评测产出（eval_summary.json / eval_report.md / comparison_table.md）
```

## 隔离保证（防止 Baseline 偷读 Ours 脚手架与知识库）

`setup_baseline.py` 生成的 `.harness/settings.json` 强制执行四重隔离：
1. **零自定义 MCP**：显式禁用本机 `~/.openharness/settings.json` 中的全部 MCP（含 `rsi-server`）；
2. **目录硬封锁**：`path_rules` 禁止读写 `rsi-mono2esls/`（含 `seeds/`、`agents/`、`runs/`、脚手架源码）、`Mono2Sls-artifacts/`（含官方测试套件）、`docs-workspace/`、`m2s-mcp-server/`、`demo/`、`benchmarks/scripts|prompts|results` 以及同级其他基线目录；
3. **单体只读 + 写范围锁定**：`monolith/` 禁止写入，`writable_paths` 仅放行 `workspace/` 与系统临时/CDK/npm 缓存；
4. **环境变量净化**：`launch_oh.ps1` 自动清除 `PYTHONPATH` 与全部 `RSI_*` 环境变量。

> **可选加强隔离（推荐）**：若希望连 Python 环境中也不安装 `rsi-mono2esls`，可先建一个干净的 venv（仅装 `boto3 pytest requests`），并在 `setup_baseline.py` 传入 `--python <clean_venv>\Scripts\python.exe`，同时可用 `--dest D:\Benchmarks\mono2sls_baselines` 将隔离目录放到仓外。

---

## 快速上手

### 1. 初始化隔离工作区（支持 `ecommerce` / `bookstore` / `acmeair`）
```powershell
C:\Users\36029\miniconda3\envs\mono2esls\python.exe D:\Emma\MyLab\Mono2SLs\benchmarks\scripts\setup_baseline.py `
  --method both --app ecommerce --max-hours 4 --max-deploy-rounds 5
```

### 2. 启动 `Agent-Base` 或 `Agent-Perf`
- 使用 OpenHarness 一键启动：
  ```powershell
  powershell -ExecutionPolicy Bypass -File D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-ecommerce\.harness\launch_oh.ps1
  powershell -ExecutionPolicy Bypass -File D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\.harness\launch_oh.ps1
  ```
- 若使用其他 CLI Agent（如 Claude Code / Codex），把 `.harness\prompt.md` 作为提示词、工作目录设为对应隔离目录即可。

### 3. 统一黑盒评测（用冻结的 `ecommerce-live-03` 尺子）
Baseline 跑完后会写出 `workspace/baseline_summary.json`（含 `base_url` 与 `stack_names`），直接运行统一评测：
```powershell
C:\Users\36029\miniconda3\envs\mono2esls\python.exe D:\Emma\MyLab\Mono2SLs\benchmarks\scripts\evaluate_baseline.py `
  --ref-run D:\Emma\MyLab\Mono2SLs\rsi-mono2esls\runs\ecommerce-live-03 `
  --summary D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-perf-ecommerce\workspace\baseline_summary.json `
  --points L1,L4,L6_15x,BURST --duration-s 60
```
- 评测前先演练检查参数（不打真实 AWS）：加 `--dry-run`。
- 评测外部工具（如 `Mono2SLS`）：直接传 `--method mono2sls --run-tag mono2sls-ecommerce --base-url <URL> --stack-names <STACK>`。
- 评测脚本会自动把 `<ref-run>/loadtest` 复制到结果目录下的 `_prep_sandbox/` 运行，**不会向 `<ref-run>` 写入任何文件**。

### 4. 生成论文横向对比表
```powershell
C:\Users\36029\miniconda3\envs\mono2esls\python.exe D:\Emma\MyLab\Mono2SLs\benchmarks\scripts\evaluate_baseline.py `
  --compare D:\Emma\MyLab\Mono2SLs\benchmarks\results\agent-base-ecommerce `
            D:\Emma\MyLab\Mono2SLs\benchmarks\results\agent-perf-ecommerce `
  --out-dir D:\Emma\MyLab\Mono2SLs\benchmarks\results\comparison-ecommerce
```
产出 `comparison_table.md` 与 `comparison_table.json`。评测完毕后按 `baseline_summary.json` 中的 `teardown_commands` 清理云上资源即可。
