# 最终报告：bookstore-1127-a7c9

生成时间：2026-12-03 16:12。由调度器按文件和事件生成。

## 最后一次检查

- gate_final：通过。gate(final) PASS
- judge_full：通过。run_judge PASS: {'cases': {'dropped': 9, 'migration-change': 2, 'pass': 26}, 'fault_runs': {'dropped': 3, 'pass': 15}}
- delta_full：通过。delta tests PASS: 12/12

## 每一层在什么环境下检验

- 裁判的预期（单体）：本机进程，DynamoDB 后端 ddblocal。
- 裁判（目标）：rie，后端 ddblocal，判定 PASS，代码 {'code': 'working tree', 'head': '211fcef', 'uncommitted_output_changes': []}。
- 增量测试：rie，后端 ddblocal，判定 PASS（12/12），代码 {'code': 'working tree', 'head': '211fcef', 'uncommitted_output_changes': []}。
- 故障行为基准 B0：rie，15 次运行。
- 正确性检查是本机检验：RIE 容器和 DynamoDB Local 或 dynalite。
- 性能判决：1 个改动有 AWS 实测（同一区域部署、B0 与候选交替测量，候选栈测完拆除；正确性检查不在 AWS 上做）。

## 裁判和强度

- 裁判 v1，2026-11-28T06:09:30Z 冻结：37 个用例（{'P': 37, 'R': 0}），17 个故障场景。
- 单体的行覆盖率：581/611（95.1%）。必须的响应 45/48 cited, 3 exempted，业务规则 55/80 cited。
- 变异检验：62 个变异体，抓住 58 个，等价 3 个，检出率 0.983；并行改串行的反向检查：{'serial': 'survived'}。

## 缺口

- 21 条：delta 1，judge 7，none 13

## O1 架构级改动（B0 → B0P）

- O1 候选 1 个，接受 0 个：
  - C1（I1，blocked_by_coverage）commit ae26309e1af3

## O2 局部优化（B0P → final）

- 改动请求 2 个：kept 1，reverted 1
- 保留 C1（kept）：rule:R4；AWS 实测 kept：Duration better，边际成本 no_diff，guard p50 not_applicable / p95 not_applicable / 冷启动 no_diff
- 建议（advisories，未实施）4 条：
  - orders-create issues three dependent steps in sequence: PutItem OrdersTable, then Promise.all of one DeleteItem CartTable per book, then one awaited SendMessage to BestsellerUpdateQueue (output/lambda
  - Three read endpoints answer with one full-table Scan and are charged read capacity proportional to table size: books-list (no category) and search-books scan BooksTable, bestsellers-list scans Bestsel
  - Reads of BooksTable and BestsellersTable are on the hot path of three endpoints (books-list, search-books, bestsellers-list) and are re-read on every request; a module-level TTL cache would cut the pe
  - All 12 functions run on x86_64 in output/template.yaml; the runtime is nodejs22.x and there is no native binary in any function's package, so Globals.Function.Architectures: [arm64] is legal and the L

## 裁定

- 共 7 条，其中人工裁定或确认 0 条，还在等人 0 条。
- R-A1-a2-1（migration-change，decided）：Unprotected requests: the monolith's authMiddleware answers 401 {"error":"Authentication required..."} itself; on the target the API Gateway Cognito authorizer  → Yes - migration-change. Every business endpoint still requires an identity and still answers 401 to a missing or invalid token, but the status body is the gatew
- R-A1-a2-2（migration-change，decided）：The four /api/auth/* endpoints (register, login, refresh, me) do not exist on the target; the judge prepares identities and tests them on the monolith. Is their → Yes - migration-change. POST /api/auth/register, POST /api/auth/login, POST /api/auth/refresh and GET /api/auth/me are not provided by the target; the client us
- R-A1-a2-3（migration-change，decided）：The monolith's bestseller update after an order was fire-and-forget and swallowed failures (console.error only). On the target it is an SQS consumer that report → migration-change, invisible over HTTP: the order response (200 {message, orderId}) and its timing guarantee stay as the monolith left them (orders-create only a
- R-A1-a2-4（migration-change，decided）：The monolith's bodyParser.json rejects a request body above 100KB with 413 {error}. On the target the body is parsed inside the function behind API Gateway's 10 → Yes - migration-change, not observable in the judge's cases (every request body there is a small JSON document): a body above 100KB is no longer rejected with 4
- R-A1-a2-5（migration-change，decided）：The monolith has no 404 handler, so Express' finalhandler answers an unknown path or an undefined method with an HTML page. On the target API Gateway answers it → Yes - migration-change, not observably different for any judge case (no case calls a path or method the API does not define): an unknown path or an undefined me
- R-A1-a2-6（contract，decided）：Because the bestseller update is now an SQS message, reading GET /api/bestsellers immediately after POST /api/orders may still show the pre-order salesCount. Do → No - contract, nothing to relax. The monolith also updated the counters after the response (call_graph: updateBestSellers return_value_used=false, is_awaited=fa
- R-A1-a3-1（migration-change，decided）：wb-books-malformed-authorization-header's four steps (basic-scheme, scheme-only, three-parts, lowercase-scheme) send GET /api/books with a malformed Authorizati → Yes - migration-change, identical in substance to R-A1-a2-1: the status code stays 401 and the request is still denied (no identity, no Lambda invocation, no da

## 仍未解决

- 没有。
