# rsi-mono2esls

**单体 → 混合架构迁移与自我改进（RSI）流水线**（基于 OpenHarness 运行时与确定性 v3 编排器）。

完整实现 [`docs-workspace/hybrid-migration-pipeline-design.md`](../docs-workspace/hybrid-migration-pipeline-design.md) 中的 **A–E 全流程**：

1. **Stage A（理解与基线）**：`A1` 单体静态分析 + 轻量探测 → `A2` 功能测试、冻结请求混合比、业务结果单位、种子快照与 k6 开环脚本 → `A3` S-b 规格选择与 `M-asg` 部署 → `A4` `M-ref` 容量标定（内存 `<20%` 自动回退 `A3`）与 `M-asg` 全量 `L0–L6 + 突发` 基线归档。
2. **Stage B（架构决策与推荐）**：`B1` 4 步定性收敛划边界（技术角色标签）→ `B2` 确定性硬约束门（`H1–H10 / C1–C7`）+ 104 条半结构化 Seed 驱动的 Top-k 推荐 → `B3` 工作负载级唯一入口、网络边界与 `H7` 认证承载 → `B4` 5 类全局冲突校验、一阶 `F_n/v_n` 优势区间预判与 `d_arch_candidates`。
3. **Stage C（实现与功能门槛）**：`C1` Monorepo + 按需打包重构（统一初始默认档位）→ `C2` AWS CDK TypeScript 独立全栈部署（含部署前静态合规校验）→ `C3` A2 全量功能门槛（超 3 轮或架构硬阻塞自动回退 `B4` 并记 O6）。
4. **Stage D（对称调优与架构回溯）**：
   - 主方案 `v0` 执行 `E_INIT_v0`（`v0-init`）→ `D_LOCAL_v0`（最多 5 轮、连续 2 轮早停，产出 `v0-tuned`）；
   - 触发 `D-arch` 时，在 `br` 任务板上为每个替代架构/H5 数据层替换变体 `v{k}`（最多 2 个）动态挂载**完全对称的子流水线** `C1_v{k} → C2_v{k} → C3_v{k} → E_INIT_v{k} → D_LOCAL_v{k} → TEARDOWN_v{k}`；
   - `SELECT_WINNER` 严格基于 **`tuned vs tuned`** 公平选出唯一胜出分支进入全量评估，并保留 `init vs init` 构成 2×2 四象限消融矩阵。
5. **Stage E（全量对比评估与自动清理）**：`E_FULL`（`E1–E4`）跑全量 `L0–L6 + 突发` 三层指标（Q3.6）、实测用量 × H8 公开单价（Q2 计入/单列）、Q3.5 按实测用量占比分摊（强制校验和 = 100%）及拐点 `R*/u*/ρ*/N*` → `E5` 输出 `evaluation_report.md`（含 O7 三层验收与四象限消融表）、写回 O6 实测台账、强制执行 `cdk destroy` 并巡检零残留计费资源。

## 环境依赖与安装

以下命令均从仓库根目录执行。只校验 Seed 时，完成第 1 步即可。运行完整离线测试还需要第 2 步的 Git 和 `br`。使用真实 Worker 或部署应用时，再配置第 3、4 步。

### 1. Python 环境

[pyproject.toml](pyproject.toml) 要求 Python ≥ 3.11，推荐使用已验证的 Python 3.12。运行依赖为 PyYAML ≥ 6.0、Pydantic ≥ 2.0、boto3 ≥ 1.34.0 和 MCP ≥ 1.2.0，`[dev]` 额外安装 pytest ≥ 8.0。

**安装时显式限制 `mcp<2`**。[MCP 服务](src/rsi_mono2esls/mcp_server/server.py) 导入 `mcp.server.fastmcp.FastMCP`，MCP 2.x 已移除该入口。当前包声明只指定了下限，EC2 验证使用的是 `mcp==1.30.0`。

**Windows PowerShell**（使用 Conda 以匹配当前 Worker 的路径约定）

```powershell
conda create -n rsi-py312 python=3.12 pip -y
conda activate rsi-py312
python -m pip install -e "./rsi-mono2esls[dev]" "mcp<2"
```

**Ubuntu 24.04 / Bash**（需要 `python3.12-venv`）

```bash
python3.12 -m venv "$HOME/m2s-venv"
source "$HOME/m2s-venv/bin/activate"
python -m pip install -e './rsi-mono2esls[dev]' 'mcp<2'
```

两种环境均可执行以下检查，无需模型密钥。

```sh
python -m pip check
python -c "from mcp.server.fastmcp import FastMCP"
python -m rsi_mono2esls validate-seeds
```

### 2. 任务板与离线测试

- **Git** 用于工作区快照和回滚，需能在终端执行 `git --version`。
- **[beads_rust 0.7.6](https://github.com/Dicklesworthstone/beads_rust/releases/tag/v0.7.6)** 提供任务板命令 `br`，模拟 Worker 的调度测试也会调用它。[工具定位逻辑](src/rsi_mono2esls/coord/toolchain.py) 按 `RSI_TOOLS_ROOT`、`M2S_TOOLS_ROOT`、默认目录的顺序查找，仅加入 `PATH` 不够。
- Windows x64 将 `br.exe` 放到 `D:\m2s-tools\br-0.7.6\br.exe`。若改用其他目录，将 `$env:RSI_TOOLS_ROOT` 指向包含 `br-0.7.6` 的父目录。
- Linux x86_64 下载 `br-0.7.6-linux_amd64.tar.gz`，将解压出的 `br` 放到 `~/m2s-tools/br-0.7.6/br`。新检出的代码仍查找 `br.exe`，可按下例建立兼容链接。已有 Linux 路径适配的 EC2 可跳过链接步骤。

```bash
export RSI_TOOLS_ROOT="$HOME/m2s-tools"  # 新终端中也要设置
chmod +x "$RSI_TOOLS_ROOT/br-0.7.6/br"
ln -s br "$RSI_TOOLS_ROOT/br-0.7.6/br.exe"
```

```sh
python -c "from rsi_mono2esls.coord.toolchain import exe_path; print(exe_path('br'))"
python -m pytest rsi-mono2esls/tests -q
```

### 3. 真实 Worker 与模型

真实 Worker 需要 OpenHarness 的 `oh` 命令。先确认仓库根目录的 `OpenHarness/pyproject.toml` 存在。主仓库记录的 Git 引用为 `12389f5`，EC2 使用定制版 `96a94e0`，包含权限配置、`--settings` 和 `--resume` 支持。若检出后目录为空，需要先取得对应的定制源码。

- **Windows Conda** 在流水线环境执行 `python -m pip install -e ./OpenHarness "mcp<2"`。[Worker 启动器](src/rsi_mono2esls/coord/workers.py) 在 Python 可执行文件的父目录下查找 `Scripts/oh.exe`。Windows 标准 venv 的 Python 已位于 `Scripts` 内，需另行调整该路径。
- **Linux** 可为 OpenHarness 建立独立环境。以下链接用于兼容新检出代码的 Windows 路径，已适配的 EC2 直接调用 `~/oh-venv/bin/oh`。

```bash
python3.12 -m venv "$HOME/oh-venv"
"$HOME/oh-venv/bin/python" -m pip install -e ./OpenHarness 'mcp<2'
"$HOME/oh-venv/bin/oh" --version
mkdir -p "$VIRTUAL_ENV/bin/Scripts"  # 此时激活的仍是 m2s-venv
ln -s "$HOME/oh-venv/bin/oh" "$VIRTUAL_ENV/bin/Scripts/oh.exe"
```

启动前检查实际路径，并为 OpenHarness 配置一个模型提供商。

```sh
python -c "from rsi_mono2esls.coord.workers import OH_EXE; print(OH_EXE); assert OH_EXE.is_file()"
```

以 OpenAI 为例，设置 `OPENHARNESS_PROFILE=openai-compatible`、`OPENHARNESS_PROVIDER=openai`、`OPENHARNESS_API_FORMAT=openai`、`OPENHARNESS_BASE_URL=https://api.openai.com/v1` 和 `OPENHARNESS_MODEL`。启动时通过密钥管理服务注入 `OPENHARNESS_OPENAI_API_KEY`，不要将密钥写入仓库、命令行或日志。

现有 EC2 已配置专用脚本 `~/.local/bin/m2s-gpt`，通过实例角色读取 SSM Parameter Store 的加密参数。执行 `~/.local/bin/m2s-gpt --check` 会发起一次真实模型请求。运行流水线时用 `~/.local/bin/m2s-gpt run` 替换下文的 `python -m rsi_mono2esls run`，其余参数保持一致。该脚本不随仓库安装。

### 4. AWS 部署与压测

| 用途 | 所需环境 |
|---|---|
| AWS 身份与部署 | AWS CLI v2、可供 boto3 和 CDK 使用的凭据或 EC2 实例角色。确认目标账户和区域已完成 CDK bootstrap，并具备部署、压测和清理相关资源的权限。 |
| CDK 与 Node.js 工具 | Node.js 22、npm、npx、AWS CDK CLI v2。流水线通过 `npx cdk` 调用 CDK。 |
| 应用构建与压测 | 根据应用安装其运行时及依赖。涉及容器构建时需要可访问的 Docker daemon，执行 k6 脚本时需要 k6。 |

在目标区域执行以下检查（示例为 `us-east-1`，使用默认 CDK bootstrap 栈名）。

```sh
aws sts get-caller-identity --region us-east-1
aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-1 --query "Stacks[0].StackStatus"
node --version
npm --version
npx cdk --version
docker info
k6 version
```

并发运行时，每个应用使用独立的 `--ws`，并核对云资源命名、区域配额及模型限流。迁移环境无需 held-out 解密口令，相关套件按 [eval-suites 隔离要求](../eval-suites/README.md) 在独立评测环境中运行。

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

### 全流程运行

```powershell
# 启动流水线（--mode benchmark | user）
python -m rsi_mono2esls run --ws D:\runs\app-01 --monolith D:\apps\my-monolith --mode benchmark
python -m rsi_mono2esls status --ws D:\runs\app-01
```
