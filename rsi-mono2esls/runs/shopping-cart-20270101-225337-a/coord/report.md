# rsi-mono2esls 运行报告：shopping-cart-20270101-225337-a

- 调度器在 A3 后停止，结果为 **stopped**。
- 下表只统计调度器启动记录。A4 由隔离测量脚本另行执行，因此表内启动次数为 0。**A4 未验收，未冻结。** A4 跑完 8 个点，前 7 个点的汇总标记通过。突发时 10 类请求均未达到服务目标，最高单类错误率 14.29%，未扩容。
- [A4 验收与逐点汇总](../eval/masg_baseline/review.json) · [执行轨迹](run/A4/trace.jsonl) · [异常分类](run/A4/errors.log)

- 模板：hybrid_ae

| 任务 | 变体 | 状态 | 启动次数 | 最后检查 |
|---|---|---|---|---|
| A1 | - | closed | 1 | write_scope✓；tools_unchanged✓；check_a1_profile✓ |
| A2 | - | closed | 1 | write_scope✓；tools_unchanged✓；check_a2_workload✓ |
| A3 | - | closed | 1 | write_scope✓；tools_unchanged✓；check_a3_baseline✓ |
| A4 | - | open | 0 |  |
| B1 | - | open | 0 |  |
| B2 | - | open | 0 |  |
| B3 | - | open | 0 |  |
| B4 | - | open | 0 |  |
| C1_v0 | v0 | open | 0 |  |
| C2_v0 | v0 | open | 0 |  |
| C3_v0 | v0 | open | 0 |  |
| E_INIT_v0 | v0 | open | 0 |  |
| D_LOCAL_v0 | v0 | open | 0 |  |
| D_ARCH_DECIDE | - | open | 0 |  |
| SELECT_WINNER | - | open | 0 |  |
| E_FULL | - | open | 0 |  |
| E5 | - | open | 0 |  |
| E5_CLEANUP | - | open | 0 |  |
