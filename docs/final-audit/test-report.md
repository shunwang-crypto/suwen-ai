# 实际测试报告

最新会话收尾：前端全量 **232 passed**；真实隔离 PostgreSQL 的课程与 Memory 回归
**9 passed**；重命名原先的 500 已真实复现并修复。多轮在线聊天、自动提取、跨会话召回及撤销
已实测，测试数据按 ID 清理。具体命令、失败、源码和部署镜像见
[会话分类、公式入口与测试数据收尾](native-live-deployment.md#会话分类公式入口与测试数据收尾)。

最新在线实测与服务器状态见 [native-live-deployment.md](native-live-deployment.md)；
以下各阶段保留当时的执行记录，付费授权、部署及数据状态以对应阶段说明为准。

日期：2026-12-14，Asia/Shanghai。没有调用真实付费模型/SMTP/支付。日志位于本机 /tmp/suwen-final-s*.log；源码ZIP排除日志。

## S0 基线

- 分支 course-learning；HEAD 1ad72c60b56990866fe2bad551cf82c249ff9e80；工作区初始干净。
- `make docs-check lint compile migration-check`：退出0；Ruff、编译、字体下限检查、5份原维护文档链接通过；Alembic唯一head 0047。日志 /tmp/suwen-final-s0-static.log。
- `LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib /home/shunw/miniforge3/envs/eduagents/bin/python -m pytest tests/unit -q`：退出0，1116 passed、12 skipped、5 warnings，131.58秒。12项Milvus测试因基线命令未设置显式URI跳过，不算通过；S3使用真实Milvus单独验收。日志 /tmp/suwen-final-s0-unit.log。
- 已安装SDK deepseek-harness-sdk 0.2.2rc2；pymilvus 3.0.4；Compose固定Milvus v3.0.7。现有环境安装了langgraph 1.2.9和qdrant-client 1.18.0；不以此证明新安装已去依赖。
- 本机实际配置 app_env=dev、gateway_mode=live、embedding_mode=ollama、vector_store_backend=milvus、plan_generation_mode=guided。测试conftest显式强制stub、关闭SMTP并使用临时数据。未经测试启动的实际live配置不会用于验收。
- 盘点716个源码/配置/测试文件；未声称逐行审计。仓库无根AGENTS.md；Web有Next.js版本说明，修改Web前按其读取本地文档。
- 文件扫描误传不存在的compose.yml导致一次rg退出2；已确认实际Compose文件命名，属于盘点命令错误，不是产品测试失败。

## 历史证据

前一批1128单元/340集成/25跳过见已提交JSON；这些不是本轮新通过计数。

S0新增的五份交付文档已纳入显式文档白名单，未放开任意文档：`python scripts/check_docs.py`退出0（10份）；`python -m pytest tests/unit/test_check_docs.py -q`退出0，5 passed（0.10秒）。PostgreSQL 18.4；本机Milvus容器以v3.0.7运行，SDK二进制可用。仅启动此前本地测试服务，未迁移或查询用户业务数据。

## S1 安全与权限

所有集成命令均使用项目Python、LD_LIBRARY_PATH=项目env/lib、INTEGRATION=1；真实Milvus测试加EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530。数据库与Redis均由conftest建立一次性资源；模型/邮件/支付不使用真实付费服务。

| 命令（python -m pytest后参数） | 退出码 / 结果 | 日志 |
|---|---|---|
| tests/integration/test_final_security.py -q --tb=short（修改前） | 1；6 failed，其中首次org夹具RLS错误；其余5个业务问题真实复现 | /tmp/suwen-final-s1-reproduction.log |
| test_final_security.py -k org_mutations -q --tb=short（修正夹具后，修改业务前） | 1；1 failed、5 deselected；成员变更未等待Org锁 | /tmp/suwen-final-s1-org-reproduction.log |
| tests/unit/test_final_web_fetch.py tests/unit/test_final_production.py tests/unit/test_security.py -q --tb=short | 0；34 passed、0 skipped，0.92秒 | /tmp/suwen-final-s1-web-production.log |
| tests/integration/test_final_security.py tests/integration/test_auth_flow.py tests/integration/test_password_reset_flow.py tests/integration/test_lifecycle.py::test_disable_enable_user -q --tb=short | 0；23 passed、17 warnings，14.36秒 | /tmp/suwen-final-s1-auth-accepted.log |
| tests/integration/test_tenant_isolation.py tests/integration/test_org_kb.py tests/integration/test_lifecycle.py tests/integration/test_email_registration.py tests/integration/test_registration_invites.py tests/integration/test_memory_context.py tests/integration/test_document_consistency.py tests/unit/test_harness_boundaries.py -q --tb=short | 0；57 passed、31 warnings，99.25秒 | /tmp/suwen-final-s1-boundary-accepted.log |
| tests/unit/test_model_credentials.py tests/integration/test_model_credentials_flow.py tests/unit/test_email_verification.py tests/unit/test_emailer.py tests/unit/test_registration_invites.py tests/unit/test_captcha.py tests/unit/test_chat_attachments.py -q --tb=short | 0；38 passed、1 warning，8.62秒 | /tmp/suwen-final-s1-peripheral-security.log |
| MIGRATION_TESTS=1 tests/integration/test_migration_0048.py -q --tb=short | 0；1 passed，8.05秒；临时库升级/回退，ID与hash保留，disabled旧用户代际2 | /tmp/suwen-final-s1-migration-accepted.log |

Web：apps/web内 `npm run test:unit -- lib/__tests__/auth-refresh.test.ts`退出0，4 passed（1.07秒）；`npx eslint lib/api.ts lib/__tests__/auth-refresh.test.ts`及`npx tsc --noEmit`退出0。浏览器锁是受控Web Locks单测，不声称已经真实多标签浏览器压测。

开发中失败保留：/tmp/suwen-final-s1-auth-verified.log（5通过/1失败，竞争时间在锁前计算）；/tmp/suwen-final-s1-auth-regression.log（旧即时重放断言与新五秒竞争契约不一致）；/tmp/suwen-final-s1-auth-final.log（8 failed/14 passed，新列首次映射到错误类）；/tmp/suwen-final-s1-boundary-regression.log（56 passed/1 failed，旧解封断言仍期待旧凭据有效）。映射与时间计算已纠正；旧回归改为显式验证窗口外盗用、解封后旧凭据拒绝和重新登录，未删除测试或放宽权限。Checkpoint读不到记录返回空TaskRecord，夹具已改为同时检查PG无行与空state/archive。

源代码Ruff、compileall、文档10文件链接及diff检查退出0。既有依赖弃用warning不计为通过/失败。


## S2 正式依赖与历史兼容

环境与S1相同，所有数据库/向量集合均为本轮临时资源；没有查询历史用户数据。正式安装已移除qdrant-client，离线extra与原工具/测试保留在scripts/legacy和tests/legacy。主CI配置已整改，本机执行结果不代表远端CI已经运行。

| 实际命令 | 退出码 / 结果 | 日志 |
|---|---|---|
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/unit/test_answer_cache.py -q` | 0；14 passed，53.60秒；真实Milvus Dense-only语义缓存 | /tmp/suwen-final-s2-cache.log |
| `python -m pytest tests/unit/test_guided_plan.py tests/unit/test_native_agent_tasks.py -q` | 0；37 passed，31.95秒；真实SDK+控制模型 | /tmp/suwen-final-s2-plan.log |
| `python -m pytest tests/unit/test_diagnose_pending_cleanup.py tests/unit/test_vector_repair_tools.py tests/unit/test_purge_runtime_data.py tests/unit/test_guided_plan.py tests/unit/test_native_agent_tasks.py -q`（显式Milvus URI） | 0；69 passed，31.92秒 | /tmp/suwen-final-s2-unit.log |
| `python -m pytest tests/unit/test_formal_dependencies.py -q` | 0；1 passed，3.07秒；subprocess导入拦截 | /tmp/suwen-final-s2-imports.log |
| `INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/integration/test_legacy_cleanup.py tests/integration/test_stream_auth_fix.py tests/integration/test_plan_publication.py tests/integration/test_agent_collaboration.py -q` | 0；24 passed、9 warnings，58.31秒 | /tmp/suwen-final-s2-integration-accepted.log |
| `INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/integration/test_legacy_cleanup.py tests/unit/test_diagnose_pending_cleanup.py tests/unit/test_formal_dependencies.py -q` | 0；18 passed，16.94秒；真实PG缺表/部分旧表与真实Milvus诊断 | /tmp/suwen-final-s2-diagnostic-accepted.log |
| `INTEGRATION=1 MIGRATION_TESTS=1 LEGACY_TESTS=1 python -m pytest tests/legacy -q` | 0；6 passed，5.00秒；真实旧SDK格式迁移、RLS、保留旧表与本地Qdrant离线兼容 | /tmp/suwen-final-s2-legacy.log |
| `make docs-check lint compile migration-check` | 0；10文档、Ruff、compileall、唯一head0048 | /tmp/suwen-final-s2-static.log |

开发中失败：/tmp/suwen-final-s2-integration.log为不存在的测试文件，退出4，无测试执行；/tmp/suwen-final-s2-diagnostic.log为新夹具未先ensure_ready，1 failed/17 passed，已补充真实建集合后重跑；/tmp/suwen-final-s2-lint.log为4项格式错误，已修正。安装镜像下载缓慢的两次受控中止记在clean-install.log和clean-install-direct.log，均不计通过。没有删除失败业务测试。


S2最后补充：全新`/tmp/suwen-final-s2-clean-env`由Python 3.12.13创建，正式`pip install -e packages/core -e apps/api -e apps/worker pytest pytest-asyncio fakeredis[lua] httpx ruff`退出0；使用独立PIP_CONFIG_FILE=/dev/null及pypi.org，日志clean-install-isolated.log。`find_spec('langgraph')/find_spec('qdrant_client')`均为None，SDK0.2.2rc2、pymilvus3.0.4。`pip check`退出0，无破损依赖（clean-dependencies.log）。

- 新环境`EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/unit/test_formal_dependencies.py tests/unit/test_guided_plan.py tests/unit/test_native_agent_tasks.py tests/unit/test_milvus_store.py -q`退出0，49 passed、0 skipped，114.31秒；真实SDK/真实Milvus，控制模型；日志clean-regression.log。仅Qdrant来源迁移测试移入tests/legacy，11项原生Milvus测试保留在正式目录。
- 新环境`INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/integration/test_auth_flow.py tests/integration/test_legacy_cleanup.py tests/integration/test_plan_publication.py -q`退出0，17 passed、1 warning，28.93秒；真实PG/Redis/SDK/Milvus；日志clean-pg.log。
- 新环境`make docs-check lint compile migration-check PY_ENV=/tmp/suwen-final-s2-clean-env`退出0；日志clean-static.log。
- 增加旧chat会话定向清理后的同一诊断命令退出0，18 passed，17.91秒；日志diagnostic-final.log。
- `INTEGRATION=1 MIGRATION_TESTS=1 LEGACY_TESTS=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/legacy/test_qdrant_milvus_migration.py -q`退出0，1 passed，7.31秒；保留源索引、复制ID/归属/检索/删除隔离；日志offline-vector.log。

上述补充日志完整路径统一为`/tmp/suwen-final-s2-<名称>`。Pytest最新环境的fixture scope弃用warning在执行前出现，记录保留。原审查的正式依赖遗漏已由fresh安装验证，未修改用户共享环境中的已有旧包。


## S3 既有整改验收（不重构）

命令使用项目Python、LD_LIBRARY_PATH=项目env/lib；集成INTEGRATION=1和显式Milvus URI；迁移额外MIGRATION_TESTS=1。本阶段没有业务代码改动、没有新迁移。S2的新环境11项真实Milvus与计划确认回归复用证据，不重复重构。

| 实际pytest参数 / 评测命令 | 退出码 / 结果 | 日志 |
|---|---|---|
| `tests/unit/test_task_memory.py tests/unit/test_plan_memory_prefetch.py tests/unit/test_plan_memory_scope.py tests/unit/test_reflection.py tests/unit/test_evidence_management.py tests/unit/test_local_evidence_budget.py tests/unit/test_qrels_eval.py tests/unit/test_retrieval_service.py tests/unit/test_chunking.py tests/unit/test_document_recognition.py tests/unit/test_cleanup_outbox.py tests/unit/test_cleanup_progress.py tests/unit/test_task_stream_buffer.py tests/unit/test_runtime_resources.py tests/unit/test_dsh_runtime.py -q` | 0；155 passed，26.87秒 | /tmp/suwen-final-s3-unit.log |
| `tests/integration/test_task_memory.py tests/integration/test_memory_lifecycle.py tests/integration/test_memory_async.py tests/integration/test_memory_context.py tests/integration/test_memory_performance.py tests/integration/test_plan_memory_prefetch.py tests/integration/test_evidence_registry.py tests/integration/test_document_consistency.py tests/integration/test_pdf_recognition_ingestion.py tests/integration/test_cleanup_outbox.py tests/integration/test_harness_recovery.py -q` | 0；76 passed、1 skipped、10 warnings，116.19秒；跳过项是未设置输出的性能用例 | /tmp/suwen-final-s3-integration.log |
| `MEMORY_BENCHMARK_OUTPUT=/tmp/suwen-final-s3-memory-performance.json python -m pytest tests/integration/test_memory_performance.py -q`（同样集成与Milvus环境） | 0；1 passed，15.15秒 | /tmp/suwen-final-s3-memory-performance.log |
| `tests/integration/test_migration_memory_lifecycle.py tests/integration/test_migration_document_publication.py tests/integration/test_migration_0041.py tests/integration/test_migration_0042.py -q` | 0；4 passed，25.40秒；隔离PG升级/回退/历史兼容 | /tmp/suwen-final-s3-migrations.log |
| `python -m eval.run_memory_eval --output /tmp/suwen-final-s3-memory-eval.json` | 0；22/22合成用例，Hit@4/Recall@4/MRR@4/返回Precision均1.0，负例误召回0，0模型/Embedding调用 | /tmp/suwen-final-s3-memory-eval.log |
| `python -m eval.run_evidence_regression --uri http://127.0.0.1:19530 --output /tmp/suwen-final-s3-evidence-eval.json` | 0；真实Milvus3.0.7、3文档完整qrels，活动容量1，新证据可进入/旧合法ID可引用；Recall@2=0.5，nDCG@2=0.6131471927654584；1控制核验调用、费用0 | /tmp/suwen-final-s3-evidence-eval.log |
| `python -m eval.capture_harness_resource_baseline --samples 5 --output /tmp/suwen-final-s3-harness-performance.json` | 0；真实SDK与控制模型，小样本前后运行/工具撤销/失败记录 | /tmp/suwen-final-s3-harness-performance.log |

100条合成Memory、真实PG、并发1：5次冷查询P50/P95=50.956/70.356ms；每次冷查询后6次重复，共30次温查询=50.986/68.769ms；全部向量预计算后30次=44.098/54.256ms。后台100次固定向量调用耗时4777.959ms；模型调用/费用0。此测量包含零延迟固定Embedding与DB/服务开销，不代表真实语义质量和生产模型耗时；温查询可能仍含有界补算。平台WSL2 Linux6.6.87.2 x86_64/glibc2.35；硬件补充见最终S7。

SDK比较基线8ebacebec519b12177ddbe07b312af2c9f6e1021，固定SDK0.2.2rc2，单进程并发1，每实现先丢弃1次预热、5个样本。启动P50/P95：旧413.181/461.577ms，当前454.225/462.057ms；总耗时旧952.975/997.856ms，当前1006.166/1022.222ms。当前小样本略慢，不能证明吞吐/延迟改善。旧工具集合被撤销仍执行read_step，当前拒绝HARNESS_TOOL_DENIED且0工具执行；旧归档超限覆盖PROVIDER_OFFLINE，当前保留原provider错误。各样本归档字节/文件/checkpoint次数/字节及模型次数保留JSON；未测DB WAL与大规模归档。

教材15题完整同口径四路检索/顺序并发BGE-M3对比：本轮阻塞。题目文件在仓库，但完整冻结教材语料/receipt不在仓库；dl12 qrels明确complete=false、仅部分相关原文标注。没有读取原应用库/旧用户向量，不把旧eval/results当新成绩，不把三文档或固定向量测试当教材/真实模型质量。完整Recall不可计算；章节Hit与完整Chunk Recall区分。没有发现需要本阶段重新修改的P0。

S3实测环境补充：CPU Intel Core i7-14650HX，环境可见12个逻辑CPU，MemTotal 7,984,324kB（WSL可见内存）；上述小样本同机执行，不代表部署服务器硬件。


## S4 学习闭环整改

所有集成使用INTEGRATION=1、显式Milvus URI与项目Python/LD_LIBRARY_PATH；数据为一次性PG/Redis/向量集合，评分/分类/申诉为控制模型，没有真实付费服务。0049仅在隔离库升级/回退。

| 实际命令参数 | 退出码 / 结果 | 日志 |
|---|---|---|
| `python -m pytest tests/integration/test_final_learning.py -q --tb=short`（修改前） | 1；5 failed，4个业务问题复现，1个KC夹具缺少FK行 | /tmp/suwen-final-s4-reproduction.log |
| `python -m pytest tests/integration/test_final_learning.py -k appeal -q --tb=short`（夹具修正，修改业务前） | 1；1 failed、4 deselected；旧0.5134146，保留后续证据应0.8608241 | /tmp/suwen-final-s4-appeal-reproduction.log |
| `tests/integration/test_final_learning.py tests/integration/test_assessment_submissions.py tests/integration/test_reviews_flow.py tests/integration/test_feedback_appeal.py tests/unit/test_grading.py -q --tb=short` | 0；40 passed、15 warnings，18.35秒 | /tmp/suwen-final-s4-accepted.log |
| `tests/integration/test_final_learning.py tests/integration/test_assessment_submissions.py tests/integration/test_reviews_flow.py tests/integration/test_feedback_appeal.py tests/integration/test_learning_resources.py tests/integration/test_error_imports.py tests/integration/test_plan_reinforcement_evidence.py tests/integration/test_quiz_kc_loop.py tests/integration/test_profile_reports.py tests/integration/test_plan_concepts_endpoint.py tests/integration/test_kb_kc_graph_endpoint.py tests/integration/test_metacognition_flow.py tests/integration/test_tutor_profile.py -q --tb=short` | 0；84 passed、46 warnings，69.04秒；包含新增本人/跨用户只读评分状态 | /tmp/suwen-final-s4-stage-accepted.log |
| `tests/unit/test_grading.py tests/unit/test_quiz_kc_contract.py tests/unit/test_quiz_kc_scope.py tests/unit/test_kc.py tests/unit/test_kc_bootstrap.py tests/unit/test_kb_kc_graph.py tests/unit/test_plan_concepts.py tests/unit/test_plan_kc_dependency.py tests/unit/test_bkt.py tests/unit/test_fsrs_fit.py tests/unit/test_fsrs_params.py tests/unit/test_metacognition.py tests/unit/test_tutor_tools.py -q` | 0；141 passed，1.34秒 | /tmp/suwen-final-s4-unit.log |
| `MIGRATION_TESTS=1 tests/integration/test_migration_0049.py tests/integration/test_final_learning.py -q --tb=short` | 0；13 passed、3 warnings，12.67秒；真实低权限PG Identity Sequence/RLS、来源数据保留、旧Owner/取消/时间顺序 | /tmp/suwen-final-s4-migration-and-races.log |
| `tests/integration/test_metacognition_flow.py tests/integration/test_final_learning.py -q --tb=short`（修正旧重复答案断言） | 0；15 passed、6 warnings，11.93秒 | /tmp/suwen-final-s4-final-races-corrected.log |
| `tests/integration/test_assessment_submissions.py tests/integration/test_final_learning.py -q --tb=short`（有效缓存结果支持显式retry、只重调未评分题） | 0；25 passed、13 warnings，21.87秒 | /tmp/suwen-final-s4-cached-recovery.log |
| `tests/integration/test_assessment_submissions.py -q --tb=short`（账本request_id改为32字符稳定UUID） | 0；11 passed、8 warnings，14.39秒 | /tmp/suwen-final-s4-billing-id-regression.log |

Web：apps/web中`npm run test:unit -- components/quiz/__tests__/pending-grading.test.tsx`退出0，3 passed，0.927秒；`npx tsc --noEmit`与定向ESLint均退出0（ESLint日志/tmp/suwen-final-s4-web-lint.log为空，无错误）。进度按钮读业务状态，不发评分请求；没有声称真实浏览器E2E通过。已按Web AGENTS阅读Next16 use-client和Vitest本地指南。

开发中失败保留：first-regression.log 13 passed/2 failed（旧并发相同结果断言、旧事务失败全删断言），已用事务外等待保留原并发重放契约，证据失败改为保留pending与缓存评分并检验模型调用1次；full-regression.log 80 passed/1 failed（旧元认知测试静默接受重复题），改为422零写入后验证合法单题/用户隔离；final-races.log 12 passed/3 failed（一次误把断言补充放进公共登录helper），已按当前Git版本恢复helper、仅改对应测试，重跑15项及完整84项通过。Ruff的一次unused variable、一次zip strict、一次import排序已纠正。未删除测试或放宽权限。

既有S0/S1/S2/S3基线保持可追踪。本阶段不宣称评分质量、学习收益或生产性能提高；代价是主观评分多次短PG事务换取锁释放与可恢复提交。已缓存评分的证据失败恢复0额外模型调用；PG评分缓存写失败/供应商未知响应仍可能重复调用，S5继续核查费用。旧题目无历史快照、旧BKT顺序/结果无法核实、已复习FSRS与确认Plan如何人工撤销是明确保留边界。

## S5 网关与费用

项目Python3.12.13、真实一次性PG18.4/Redis、本地aiohttp Provider；控制模型、0真实支付/SMTP/供应商费用。

- `python -m pytest` 预算、钱包、路由、BYOK、成本与Team阶段单元回归：退出0，120 passed、5 warnings，59.71秒；`/tmp/suwen-final-s5-unit-stage-accepted.log`。
- `INTEGRATION=1 python -m pytest tests/integration/test_billing_flow.py tests/integration/test_model_credentials_flow.py tests/integration/test_agent_collaboration.py -q`：退出0，32 passed、7 warnings，40.27秒；`/tmp/suwen-final-s5-integration-accepted.log`。
- `INTEGRATION=1 MIGRATION_TESTS=1 python -m pytest tests/integration/test_final_billing.py tests/integration/test_migration_0050.py -q`：退出0，10 passed，9.76秒；`/tmp/suwen-final-s5-billing-accepted.log`。真实HTTP传输覆盖取消未知费用、重试、PG失败/响应丢失、Redis结算失败、双并发透支、注销与0050升级/回退。
- `make docs-check lint compile migration-check`：退出0，head0050；`/tmp/suwen-final-s5-static.log`。

修改前取消后的预扣从20降为0，真实复现1 failed（`/tmp/suwen-final-s5-reproduction.log`）。过程中旧Stub未提供usage导致已知/未知断言不匹配、provider传输连接受本机代理影响、旧钱包过期身份期望及Team流式结算断言已分别调整为明确的真实/未知状态与本地受控传输；开发日志保留在s5-first-regression/unit/wallet/team-stream等文件，不删除测试。

新链路：ChatRequest→OpenAIGateway请求scope→每次ProviderCallsMixin→ProviderAttempt(pending稳定ID)→真实HTTP→actual/unknown→Redis结算/outbox与PG UsageLog/WalletLedger事务→故障回放。未知不当作0真实费用，返回费用/Token统计区分实际与估计。calls为任务硬计数，金额维持产品软额度；不声称任意故障Exactly-once。

S5续接核验：`make test-unit TEST="tests/unit/test_cost_safety.py tests/unit/test_agent_collaboration.py tests/unit/test_byok_gateway.py tests/unit/test_provider_routing.py"`退出0，47 passed、3 warnings，52.47秒（handoff-regression.log）。新增真实Provider边界拒绝重试预算绕过，Provider未被调用。`make docs-check lint compile migration-check`退出0（handoff-static.log）。

## S6 资源与外围

与S5相同本机/项目环境；真实一次性PG/Redis/Milvus，控制网关，无真实外部模型/SMTP/支付。

| 实际命令 | 退出码与结果 | 日志 |
|---|---|---|
| `make test-unit TEST='tests/unit/test_final_resources.py tests/unit/test_web_search.py tests/unit/test_chat_attachments.py tests/unit/test_security.py'` | 0；34 passed，1.82s | `/tmp/suwen-final-s6-unit-accepted.log` |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_final_peripheral.py tests/integration/test_tutor_async.py tests/integration/test_lifecycle.py tests/integration/test_auth_flow.py tests/integration/test_password_reset_flow.py tests/integration/test_evals_teacher.py'` | 0；26 passed、21 warnings，27.68s | `/tmp/suwen-final-s6-integration.log` |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-migration TEST='tests/integration/test_migration_0051.py'` | 0；1 passed，10.56s | `/tmp/suwen-final-s6-migration.log` |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_learning_resources.py tests/integration/test_error_imports.py tests/integration/test_tutor_attachments.py tests/integration/test_tutor_profile.py tests/integration/test_profile_reports.py tests/integration/test_preferences_flow.py tests/integration/test_retention_fields.py tests/integration/test_final_security.py'` | 1；48 passed、1 failed、39 warnings，47.49s；旧ControlledStorage只模拟save，与新增save_file接口不一致 | `/tmp/suwen-final-s6-peripheral-regression.log` |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_final_security.py tests/integration/test_final_peripheral.py tests/integration/test_lifecycle.py'`（夹具模拟实际save_file，删除交错断言保留） | 0；22 passed、16 warnings，23.24s | `/tmp/suwen-final-s6-lifecycle-accepted.log` |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-unit TEST='tests/unit/test_final_resources.py tests/unit/test_answer_cache.py tests/unit/test_retention.py tests/unit/test_tutor_tools.py'` | 0；65 passed，54.90s | `/tmp/suwen-final-s6-cache-accepted.log` |
| `make docs-check lint compile migration-check` | 0；head0051 | `/tmp/suwen-final-s6-static.log` |

首轮资源单元1 failed/33 passed：测试模块导入不正确，改为httpx MockTransport重跑，未更改业务断言。首轮Ruff8项导入/Path问题已修正（first-static/lint-corrected.log）。没有删除失败测试。

bcrypt真实rounds12，单进程并发1，每路1次预热、5样本；旧同步hash耗时P50=183.511ms，新线程=175.966ms；5ms心跳的实际延迟P50/P95：旧183.570/186.519ms，新5.185/5.240ms。`LD_LIBRARY_PATH=项目env/lib 项目python /tmp/suwen-final-password-benchmark.py`退出0，原始样本/平台在 `/tmp/suwen-final-s6-password-performance.json`；这是局部阻塞测量，不是HTTP登录负载或P95生产改善。模型/费用0；Intel i7-14650HX、WSL2可见12逻辑CPU/约7.6GiB内存。

导出功能测试真实处理3MiB来源，禁止调用整文件load，按1MiB块写临时文件；1MiB单次预算明确拒绝，原DB来源保留，未发布Redis路径。未做生产峰值内存/磁盘不足/真实MinIO压测。EOF/权限/删除/错误路径与资源预算各自标注，不声称永久删除历史备份。

## S7 全量验收与修复记录

首轮使用 `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530` 和Makefile串行锁：

- `make test-unit`：退出2（内部pytest退出1），1157 passed、8 failed、5 warnings，268.32s，日志 `/tmp/suwen-final-s7-unit.log`。6项仍期待逻辑调用只有一个事件，改为显式验证每physical attempt的pending+actual/unknown、稳定ID及实际用量；1项旧Qdrant空间断言改为Milvus；1项运维RUNTIME_TABLES缺receipt，已补入只供离线清理的列表，未执行purge。
- `make test-unit TEST='tests/unit/test_dsh_runtime.py tests/unit/test_embedding.py tests/unit/test_purge_runtime_data.py tests/unit/test_stream_tool_metadata.py'`：退出0，39 passed，17.63s，日志unit-corrected-targets.log；真实SDK+控制模型。
- `make test-integration`：退出2（内部pytest退出1），376 passed、5 failed、28 skipped、191 warnings，408.13s，日志 `/tmp/suwen-final-s7-integration.log`。4项outbox断言误检查全部租户，改为只验证本次attempt全部已ack，保留其他租户未知记录；1项缓存夹具随机Chunk不在PG，改为真实已发布子块ID，权限/版本复核不放宽。
- `make test-integration TEST='tests/integration/test_final_billing.py tests/integration/test_vlse_loop.py'`：退出0，20 passed、8 warnings，23.67s，日志integration-corrected-targets.log。

后续全量重跑与最终结果继续记录于下方；不把首轮失败覆盖成通过。

S7 ARQ资源边界追加核验：源码检查固定ARQ的`ctx = {**self.ctx, **job_ctx}`说明job外层字典被复制。Worker startup创建共享export_slots与tutor_runtime_state，job副本保留同一对象引用；避免每job独立限流器和无法在Worker shutdown回收的辅导runtime。

`EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_final_peripheral.py tests/integration/test_tutor_async.py'`退出0，7 passed、6 warnings，9.23s，`/tmp/suwen-final-s7-arq-regression.log`。真实ARQ+真实Redis+asyncio.Event验证两job共用容量1、共享runtime_state身份及完成数2；含真实PG Receipt/导出回归。该新增用例在全量重跑收集之后加入，单独计数，不把它算入381个全量通过。

S7旧缓存与Prompt策略隔离补修：旧kb-source-review-v3命名空间不能证明生成期曾复核Memory，因此新非stub空间升级v4并包含Prompt Bundle内容sha256。正式模型/工具policy覆盖不能沿用旧缓存；实验override禁共享，写前校验任务实际pin的bundle。旧缓存只按既有TTL/清理生命周期保留，未删除历史集合。

- `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-unit TEST='tests/unit/test_final_resources.py tests/unit/test_answer_cache.py'`：退出0，31 passed，54.86s，`/tmp/suwen-final-s7-cache-policy-unit.log`；真实Milvus L2与受控策略/Memory变更。
- `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_vlse_loop.py tests/integration/test_final_peripheral.py'`：退出0，14 passed、10 warnings，19.89s，`/tmp/suwen-final-s7-cache-policy-integration.log`；真实PG/Redis/SDK/ARQ。

以上补修后只重跑受影响路径，不把其计数混入已执行全量回归。

S7请求体补漏：文件内read_upload_capped发生在multipart解析之后；现增加ASGI RequestBodyLimitMiddleware，在JSON解码/表单spool前按Content-Length与累计receive字节拒绝。总预算取已配置最大单文件MB+1MiB表单开销，非新增模型上下文限制；开发资源上传显式0保留原契约，production拒绝无限资源上传配置。multipart超限使用MultiPartException触发Starlette关闭已spool文件；未到达业务写入。

- `make test-unit TEST='tests/unit/test_final_resources.py tests/unit/test_final_production.py tests/unit/test_moderation_stream.py tests/unit/test_security.py'`退出0，62 passed、5 warnings，1.91s（`/tmp/suwen-final-s7-body-unit-accepted.log`）。含Content-Length、chunked JSON、chunked multipart三个真实ASGI本地请求，无LLM费用。
- `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-integration TEST='tests/integration/test_final_peripheral.py tests/integration/test_learning_resources.py tests/integration/test_lifecycle.py tests/integration/test_auth_flow.py tests/integration/test_password_reset_flow.py tests/integration/test_stream_auth_fix.py'`退出0，42 passed、32 warnings，33.34s（`/tmp/suwen-final-s7-body-integration.log`）。真实PG/Redis/Milvus/SDK/ARQ，包含上传、导出、权限、认证与流式回归。

没有把全部首轮通过计数加总为独立测试数；新增/补修均只对受影响范围重复验证。

## S7 最终汇总（不加总重复测试）

所有测试于2026-12-14在Asia/Shanghai本地执行，源码交付不包含任何.env/凭据/用户数据/转储/模型记录或运行日志。真实本机PG18.4、Redis7、Milvus3.0.7、pymilvus3.0.4、SDK0.2.2rc2；Python3.12.13；i7-14650HX，WSL2可见12逻辑CPU、约7.6GiB。模型/SMTP/支付仅控制本地网关，不使用真实付费服务。命令记录JSON保留在/tmp/suwen-final-s7-results.json和accepted-results.json；原日志不改写。

| 完整命令（全量统一EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530） | 退出码 | 结果 | 日志 |
|---|---|---|---|
| make test-unit（修正失败后重跑） | 0 | 1165 passed、0 failed、0 skipped、5 warnings，269.10s | /tmp/suwen-final-s7-accepted-unit.log |
| make test-integration（修正失败后重跑） | 0 | 381 passed、0 failed、28 skipped、190 warnings，386.47s | /tmp/suwen-final-s7-accepted-integration.log |
| make test-migration TEST='tests/integration/test_migration_*.py' | 0 | 28 passed、0 failed，112.38s；显式隔离PG升级/回退 | /tmp/suwen-final-s7-migration.log |
| make test-web | 0 | Vitest 34 files/196 passed，tsc与ESLint通过；总33.897s | /tmp/suwen-final-s7-web.log |
| make build-web | 0 | Next.js正式构建通过；13.317s | /tmp/suwen-final-s7-web-build.log |
| make docs-check lint compile migration-check | 0 | 10文档、Ruff、编译、字号门禁、唯一head0051 | /tmp/suwen-final-s7-accepted-static.log |
| make eval-memory | 0 | 22/22合成；Hit@4/Recall@4/MRR@4/返回Precision=1，负例误召回0；模型/Embedding调用0 | /tmp/suwen-final-s7-memory-eval.log |
| make eval-agents-smoke | 0 | 原生SDK控制网关3模式执行完成；29逻辑调用、费用0；不是contract或质量通过 | /tmp/suwen-final-s7-agent-smoke.log |
| make eval-prompts-smoke | 0 | 318控制网关逻辑调用、费用0；promotion_eligible=false，不更新正式版本 | /tmp/suwen-final-s7-prompt-smoke.log |

28跳过不计通过，主要是显式迁移/性能输出条件未启用；迁移另行28项通过，性能在S3显式设置输出验证。S7后续缓存/ARQ/请求体补修仅按上述31/14、7、62/42项受影响路径验证，不把追加用例混入全量1165/381数字。全量结果覆盖补修前所有原业务路径；后续源码差异与专项证据独立记录。

## 评测与失败样本的实际结论

教材四路检索及真实BGE-M3延迟仍阻塞，未新跑、未复用旧分数冒充新成绩。S3真实Milvus三文档完整qrels结果Recall@2=0.5、nDCG@2=0.6131471927654584；这证明指标/证据管理行为，不证明教材完整Recall。章节Hit与Chunk Recall分开，Recall只在完整qrels计算。

Agent控制样本plan-holdout-prerequisite：direct、single、team均completed=1，但clean=0/contract_passed=0。direct缺NO_VERIFIED_COURSE_CITATION和NO_EXPLICIT_ASSESSABLE_TASK；single另缺DEPENDENCIES_REQUIRED、LEARNING_PHASE_REQUIRED、TASK_KEY_REQUIRED；team仍缺NO_VERIFIED_COURSE_CITATION。judge_status=not_requested，不能把未评分当0真实模型质量或证明Team更好。原消融3模式不含正式默认Guided；Guided工程链路由真实SDK/控制模型回归验证，质量仍待真实评测。

Prompt控制评测promotion_eligible=false，原因holdout_contract_or_quality_violation、holdout_coverage_insufficient、quality_gain_insufficient、real_model_quality_evidence_required；holdout_quality_gain=0，保持正式版本，未自动晋升。运行命令退出0只表示评测完成。

## 有界资源实测

命令：`LD_LIBRARY_PATH=项目env/lib 项目python eval/capture_resource_baseline.py --output /tmp/suwen-final-s7-resource-baseline.json`退出0。基线8ebacebec519b12177ddbe07b312af2c9f6e1021，当前同机；活动容量4、等待4，无预热、5ms控制替代domain task，无PG/真实SDK/付费模型。它是组件微基准，不是实际API压测或生产容量。

稳定24请求（每批4）：旧/当前成功24/24，拒绝0，P50/P95/P99(ms)=5.358/6.456/6.459与5.278/5.385/5.426；接受请求组件QPS702.007/737.139。突发32请求：旧接受32、等待峰值28、拒绝0，P50/P95/P99=52.566/77.050/77.054，接受QPS413.321；当前接受8、等待峰值4、拒绝24（75%预期过载拒绝），P50/P95/P99=36.230/41.919/41.919、接受QPS189.559。由于接受样本不同，不能用延迟降幅声称吞吐提高。

6000事件且无订阅读取的buffer微基准：旧保留6000、Python tracemalloc峰值3,022,360bytes；当前溢出后断开订阅、保留1个75chars终止事件，峰值285,425bytes。生产者继续并保存最终业务结果；不证明跨实例SSE原协程恢复。完整CPU/RAM/连接池/磁盘与真实LLM负载未执行。

bcrypt round12的冷/热局部测量见S6；真实SDK启动/归档5样本见S3，当前总耗时略慢，未声称整体性能提升。


## 2026-12-15：唯一用户真实项目体验与 Memory 补修

基线 `1b28885a837c7c46d73024f0dda3d2d41de3233a`，course-learning；服务器原业务镜像 `0761a9a`。本轮用户授权使用现有在线模型。保持唯一学生账号、现有教材、原活动 Plan；未修改密码、未删除原账号或聊天、未修改简历。密码查询仅确认邮箱 agent-demo@eduagents.cn 和 bcrypt 存储，未找到明文；浏览器采用官方 refresh 会话并在结束时登出，不能算密码登录通过。

### 实际缺陷和修改

1. `reflection.py` 将按创建时间排序的可见 KC 直接截断前500个。实际722个KC，前500来自旧数学/D2L课程；当前“工具参数与执行”位于565，模型无法看到它。新增 `select_model_vocabulary`：全批消息均带课程时限制到授权的消息课程；大词表按原话中名称/别名匹配优先并稳定限500；来源核验仍保留完整词表。Commit `68ab406ba7ab45d2793fdc83f36d67bb6d459406`。
2. 真实模型体验发现同课“工具”和“工具参数与执行”被子串规则同时匹配，明确名称被误判歧义。`grounded_insight_rows` 优先精确 canonical、其次精确 alias，再采用唯一的兼容匹配；真实同名歧义继续拒绝。Commit `f9f704c70726e1b77deacbe4d9bbd153f00902a0`。
3. 服务器遗留测试配置 HARNESS_CONTEXT_WINDOW_TOKENS=8192 已移除，回到固定 SDK/项目默认1,000,000 tokens。不是100MB内存设置。本轮没有新增CPU/内存硬配额，也没有改造 Compaction、Runtime 或日志格式。

无需 Schema 迁移、重新 Embedding 或 Milvus 业务集合迁移。API/Worker 最终镜像均为 `suwen-ai-backend:f9f704c`，实际源码 SHA256 `b2ffc54aeb80f9288b11dcfa78346d2cbf16e280697e0dd101a4a4d1714b60f7`；ready=ok。两次补丁部署分别对20/21条 Harness记录验证 archive/state/pending 哈希全部保持一致，没有全量清空归档。

### 本轮真实工程测试

Python为 `/home/shunw/miniforge3/envs/eduagents/bin/python`，LD_LIBRARY_PATH 指向同环境lib。PG采用本机全新 postgres:18-alpine 临时容器、44767随机端口、独立edu/edu_app角色；fixture再创建每轮独立数据库与Redis容器，结束删除本轮资源。没有测试生产PG数据。注册配置显式REGISTRATION_MODE=open、PUBLIC_REGISTRATION=true、APP_ENV=dev，模型/Embedding为测试受控模式。

| 实际命令（其余为上述隔离环境） | 结果 | 原始日志 |
|---|---|---|
| `INTEGRATION=1 python -m pytest tests/integration/test_memory_async.py -k late_current_course -q --tb=short`（恢复旧词表表达式复现） | 1 failed、13 deselected，8.01s；模型输入中缺当前KC | /tmp/suwen-experience-memory-before.log |
| `INTEGRATION=1 python -m pytest tests/integration/test_memory_async.py -k generic_prefix -q --tb=short`（精确匹配补修前） | 1 failed、14 deselected；no_match而非recorded:1 | /tmp/suwen-experience-memory-prefix-before.log |
| `INTEGRATION=1 python -m pytest tests/unit/test_reflection.py tests/integration/test_memory_async.py tests/integration/test_insights_flow.py -q --tb=short` | 28 passed、1 warning，20.45s | /tmp/suwen-experience-memory-exact-accepted.log |
| `INTEGRATION=1 python -m pytest tests/integration/test_memory_async.py tests/integration/test_memory_lifecycle.py tests/integration/test_memory_context.py tests/integration/test_plan_memory_prefetch.py tests/integration/test_task_memory.py -q --tb=short` | 49 passed、1 failed、6 warnings，110.29s；未指定Milvus，唯一失败明确连接127.0.0.1:1，Memory已正常召回 | /tmp/suwen-experience-memory-regression.log |
| `INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:23195 python -m pytest tests/integration/test_task_memory.py -k chat_entry_points -q --tb=short` | 1 passed、5 deselected、3 warnings，18.73s；经SSH使用服务器真实Milvus，仅fixture临时Collection | /tmp/suwen-experience-memory-milvus-regression.log |
| `python -m ruff check apps/worker/src/eduagents_worker/reflection.py tests/unit/test_reflection.py tests/integration/test_memory_async.py` | All checks passed | 工具输出 |

先前一次混合执行为24 passed/2 failed：单元测试首次导入services时缓存了测试Session桩，污染后续PG测试，已先加载原依赖并重跑26项通过；添加精确匹配回归后28项通过。不移除失败断言，不放宽业务锁或权限。最初单项测试继承关闭注册的部署配置返回403，调整的是独立测试环境。以上结果不与此前S0–S7全量计数混算。

### 唯一用户实际操作

执行器为本机私有目录 `~/.local/share/eduagents-migration/20261215-project-experience/run.py`，通过SSH调用服务器API；phase持久记录ID，逐步保留错误。真实用户 `91ec9742-8c32-4a3b-9040-39cc95e53d7b`、AI Agent课程 `80935721-476e-46ba-b6fa-6f54ffce5170`。

| Phase / 操作 | 实际结果 |
|---|---|
| preflight | 23/23：健康、账户、课程/教材/KC、既有Plan、钱包、学情等；学生访问admin/teacher接口403 |
| chat | 8/8：普通聊天、同Session原生恢复、五轮课程问答及原文引用打开、无教材依据的问题拒答 |
| resources | 6/6：上传练习资料、ARQ真实模型提取3题、人工核验、正式作答与重复核验；形成2道错题 |
| quiz / practice | 3/3 + 6/6：蓝图暂停、确认生成3题、重放同Quiz；演示作答2/3正确，含真实模型主观题评分；置信校准sample_n=3、Brier=0.25；错题复习、变式及重放无重复业务记录 |
| plan | 2/2：两天每天30分钟的目标生成25/25分钟草案，未被45分钟偏好覆盖；停awaiting_confirmation，原活动Plan未被替换 |
| tutor | 4/4：手工题目草案确认、两轮ARQ辅导、同线程恢复、重放不增加Receipt |
| growth | 10/10接口步骤：反讲、KC讲解、报告刷新/读取、推荐、反馈、钱包；最初支付请求20元不是合法面额，后续使用配置允许的10元mock通道验证 |
| Memory第一次真实体验 | 五条新消息完成，但提取no_match；后续5个依赖步骤失败，原报告保留，不能当通过。由此发现精确名称/通用前缀缺陷 |
| memory_retry（第二次补修后） | 7/7：仅推进本次Session的新消息范围，未重置全用户游标；实际提取2条，召回新观察、跨课程无结果、纠正revision1→2、旧revision返回409、删除本次新增历史观察后当前纠正保留、会话继续；正式mastery_log未变化 |
| PDF、反馈评价、导出 | 一页PDF实际解析188字符并绑定聊天消息，附件聊天完成；回答评价good落库；ARQ导出2,601,125字节、45个条目，CRC全通过；ZIP含1条Memory、3次作答、1条偏好、22条Harness记录 |
| mock支付 / 报告 | 当前APP_ENV=dev、payment_provider=mock：10元模拟订单确认，额度10→20，重复确认409且不双入账，未接触真实支付；Memory控制后报告重新生成completed |
| 浏览器 | Chromium/Playwright：13页只读初检、8项实际交互复测全部通过；包含materials→courses、课程4个tab、保存原学习偏好、已作答练习历史、成长真实证据；0 pageerror/0 HTTP5xx，logout204 |

浏览器早期等待不足、网络空闲条件及重复“成长”标题的strict locator产生过工具失败，均保留日志；改为等待实际内容后通过，无Web源码修改。PDF检查最初误期待API不存在的status字段、评价使用了非法up值、用量查询误用created_at而非at：这是体验脚本错误，已用持久PDF正文/绑定、good评价和正确SQL复核；不计作生产缺陷或悄悄改写原报告。

原Plan阅读任务本轮未完成：没有可直接完成的未锁阅读任务，未强制解锁、未伪造完成证据。新Plan未批准以保留原活动计划。未执行管理员/教师提权、邀请发信、真实支付、删号、清空历史或全用户关闭个性化。

### 最终数据与费用

| 表 | 体验前 | 本轮结束 |
|---|---:|---:|
| chat_sessions / chat_messages | 12 / 22 | 18 / 56 |
| quizzes / questions / attempts | 0 / 0 / 0 | 1 / 8 / 3 |
| learning_resources / assessment_attempts / assessment_answers | 0 / 0 / 0 | 2 / 1 / 3 |
| error_items / fsrs_review_events | 0 / 0 | 4 / 1 |
| mastery_records / mastery_log / learning_events | 0 / 0 / 0 | 1 / 7 / 7 |
| learner_insights / learner_memory_heads / learner_memory_cursors | 0 / 0 / 0 | 1 / 1 / 2 |
| tutor_problem_drafts / tutor_turn_receipts | 0 / 0 | 1 / 2 |
| metacognition_predictions / explain_backs / answer_ratings / feedback | 0 / 0 / 0 / 0 | 3 / 1 / 1 / 1 |
| payment_orders / wallet_ledger | 0 / 1 | 1 / 2 |
| harness_sessions / learning_report_snapshots | 14 / 1 | 22 / 1 |

唯一用户仍为1人，原34份教材和5717条Chunk保留。UsageLog从106→204，本轮98条actual物理调用，全部为live DeepSeek Flash；报告供应商成本合计2.123750元，无pending/unknown。服务器既有LOCAL_UNLIMITED_USAGE=true，因此平台钱包没有扣除模型费用；20元余额来自原10元加10元mock充值。此成本是应用按供应商用量计算的记录，未核对供应商账单，不等于真实充值金额或教学收益。

空表的实际解释：旧checkpoints/checkpoint_blobs/checkpoint_writes/chat_threads不属于新Harness主链；orgs/org_members/organizations、registration_invites、eval_runs等本用户未使用相应授权功能；fsrs_params需要独立调参而不是一次复习；metacognition_calibrations不是每次预测必写。使用edu_app在SQL客户端浏览时，必须在同一事务设置本人app.tenant_id，否则RLS默认看不到租户表。没有为凑非空直接SQL灌入业务数据。

边界：本轮不是全模块真实质量评测，也没有验证密码登录。此前已done但零洞察的历史提取范围不会自动回放；本次只对新消息范围验证修复。依赖撤销不能收回已经显示的文本，也不等于删除原聊天。临时测试PG/Redis和本轮SSH测试隧道在交付前关闭，业务服务只保留服务器端。完整报告包不包含Cookie、Token、env、用户导出正文或被删除Memory的原文。


## 本轮0052：真实Schema退役与数据保留

源码Commit `8d45b6fb61b143ae57b0a6093e9d4b1a30310bcc`。用户授权删除无用表/列后，先核对实际服务器存量、源码引用和FK，未按空表名单直接删除。管理员审查与原学生RLS可见性不同：orgs实际有1行，属于现有共享机构功能，保留。

| 删除项 | 实际存量 / 当前用途 |
|---|---|
| organizations / users.org_id | 0行 / 全NULL；旧占位机构模型，当前使用orgs/org_members |
| chat_threads / chat_messages.thread_id | 0行 / 全NULL；无当前读写路径，聊天通过ChatSession及Harness恢复 |
| metacognition_calibrations | 0行；当前校准由真实predictions/attempts按需计算 |
| checkpoints / checkpoint_blobs / checkpoint_writes | 均0行；退出正式LangGraph主链 |
| checkpoint_migrations | 10条整数版本metadata；没有聊天或业务状态 |
| mastery_records.stability | 全NULL、无当前ORM映射；FSRS使用卡片和review event字段 |
| learner_memory_policies.blocked_fingerprints | 空列表；幂等/删除已改用来源事件、Head、范围Boundary |

测试均使用Python `/home/shunw/miniforge3/envs/eduagents/bin/python`、对应LD_LIBRARY_PATH和显式open注册测试配置。PG为本机独立postgres:18-alpine临时容器44777端口；fixture另建一次性eduagents_test_*数据库和Redis。测试不连接生产PG。Milvus通过SSH23195端口连接服务器，仅创建/删除本轮独立测试Collection。

| 实际命令 | 结果 | 日志 |
|---|---|---|
| `INTEGRATION=1 MIGRATION_TESTS=1 python -m pytest tests/integration/test_migration_0052.py tests/integration/test_migration_memory_lifecycle.py tests/integration/test_migration_0048.py -q --tb=short` | 7 passed，28.87s；从零升级、数据保留、0051兼容回退、非空旧表/指纹/未知metadata原子拒绝、真实旧writer交错 | /tmp/suwen-schema-migrations.log |
| `python -m pytest tests/unit/test_reflection.py tests/unit/test_learner_insights.py tests/unit/test_task_memory.py tests/unit/test_plan_memory_prefetch.py tests/unit/test_formal_dependencies.py -q --tb=short` | 38 passed，12.70s | /tmp/suwen-schema-unit.log |
| `INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:23195 python -m pytest tests/integration/test_memory_lifecycle.py tests/integration/test_memory_context.py tests/integration/test_insights_flow.py tests/integration/test_task_memory.py tests/integration/test_lifecycle.py tests/integration/test_auth_flow.py tests/integration/test_preferences_flow.py tests/integration/test_org_kb.py -q --tb=short` | 47 passed、32 warnings，143.41s；PG/RLS、Memory撤销/归档/正式学情、认证注销、共享课程和真实Milvus | /tmp/suwen-schema-business-regression.log |
| `python -m ruff check`（本轮全部改动Python文件） | All checks passed | 工具输出 |
| 真实服务器只读Smoke | 唯一学生授权会话：auth/kb/plans/profile/insights/wallet/tutor入口/报告200，admin403；无模型调用 | schema-cleanup/smoke.json |

实际部署：API/Worker停止写入后，以临时管理员env在新镜像执行Alembic升级，最终head0052、镜像suwen-ai-backend:8d45b6f、ready=ok。59张保留业务表数据哈希一致，22条原生会话archive/state/pending哈希一致；全部保留表行数与最初管理员审查一致。数据仍为1用户、1机构、34文档、5717 Chunk、18 ChatSession、56 Message、1 Plan、1 Memory、3 Attempt、4 ErrorItem、7 MasteryLog；没有删除原文或用户历史。初次验证脚本SQL NULL解析错误触发自动业务回滚，修正后升级成功，详见migration-and-rollback，不虚报一次成功。

当前ORM不再映射Organization/Users.org_id/blocked_fingerprints；旧0001重放所需定义单独放schema_history并排除自动Schema差异。历史测试中原blocked_fingerprints断言改为当前列不存在及删除水位不扩大，保留来源事件防复活、权限和原生会话测试。没有新增Runtime、MCP或简历改动。临时测试容器和SSH转发在完成后关闭。


## 原生 MCP Skill 与 Runtime 集成验证

本轮基线是 `course-learning` 的 `c71d6c64f2f87e802f8fa15ef54421711fcc6039`。工作区原有的
README、Qwen3 示例配置、MinerU 转发说明和 embedding 回归修改已保留；未修改简历。
SDK 与 runtime-bin 实际安装版本均为 `0.2.2rc2`，MCP 为 `1.30.0`。官方对照源码 Commit：
`ddac96760b6edf8fa0fe17cbdcf0b512f4c12b2c`。没有升级或混用 SDK，也没有 Python Skill Loader。

真实链路：`API / Worker → HarnessRuntime → RuntimeManager.lease → AgentTask / Gateway →
官方原生 Session / Agent Loop → 自定义 Model Adapter → Python ModelGateway`。
工具分为现有 HOST 回调、官方 MCP Client 调用标准 MCP Server，以及官方 `skill`。
模型响应登记精确调用 ID/参数，原生 pre-execute + 单调 guard + post-execute 再校验；
MCP 复用当前 TaskEvidence / Memory Handler，不信任模型声明的来源、用户或记忆依赖。
公开 `/mcp` 另行核验 access token、账号状态、租户与课程权限，正式写入继续由 HOST 执行。

原生 Skill Provider 发布六个元数据目录，按需加载 SKILL.md；测试使用真实原生插件，控制
ModelGateway 只负责产生可重复的 Tool Call。原生 Compaction 处理实际 MCP 与 Skill 历史，
通过 ModelGateway 计量，无工具、无用户摘要流，回收后仍能恢复。idle 时使用公开
`sessions.flush()` 与本轮 activity 回执复制不透明文件；没有修改 Session 文件格式。

测试环境：本机 Python 3.12 conda，实际 Harness 二进制；临时 PostgreSQL 18 容器，应用
连接使用 `edu_app` 非超级用户 / NOBYPASSRLS，迁移使用独立管理员连接；每次 PG 测试创建
独立数据库和 Redis 容器。真实 Milvus 是 cpu1 的 3.0.7，经只绑定本机回环的 SSH TCP 转发访问，
仅创建 `eduagents_test_*` 新集合，测试结束删除本轮集合。没有迁移、删除或重编码现有教材。

通用 Python 命令前缀为：
~~~bash
export LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib
PY=/home/shunw/miniforge3/envs/eduagents/bin/python
~~~

实际执行记录（各组独立运行，部分测试重复，不把多次运行相加冒充独立样本）：

| 命令 / 范围 | 实际结果 |
| --- | --- |
| `$PY -m pytest tests/unit -q --disable-warnings --maxfail=1` | 1185 passed，25 skipped，10 warnings，164.31 秒；跳过含未指定 Milvus 的测试，另行实测见下行 |
| `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:29530 $PY -m pytest tests/unit/test_milvus_store.py -q --disable-warnings --maxfail=1` | 11 passed，258.33 秒；原生 BM25 Function/Jieba/索引、IDF/长度、增删、权限、Dense/BM25/RRF、迁移回滚和缓存 |
| `$PY -m pytest tests/unit/test_native_extensions.py -q --disable-warnings --maxfail=1` | 8 passed，12.65 秒；独立标准 Client、原生 Client、两 Skill、复用/恢复、撤销取消、真实压缩、输出限制、超时与重放拒绝 |
| PG：`test_native_mcp_memory.py test_memory_context.py test_harness_recovery.py test_memory_lifecycle.py` | 初次组合 28 passed，83.13 秒；真实 PG 锁、撤销、业务结果和归档恢复 |
| PG：`test_native_mcp_memory.py`（追加全部业务视图与偏好撤销） | 4 passed，1 skipped，26.15 秒；跳过需付费模型显式开启的 smoke |
| PG/Milvus：`test_quiz_flow.py test_tutor_async.py test_plan_publication.py test_agent_collaboration.py test_model_credentials_flow.py test_budget_e2e.py test_memory_async.py test_plan_memory_prefetch.py test_task_memory.py` | 55 passed，12 warnings，143.14 秒 |
| PG/Milvus：`test_task_memory.py` 单独复查 | 6 passed，4 warnings，32.70 秒 |
| Web：`npm run test:unit -- --maxWorkers=2` | 34 文件、197 测试通过，20.99 秒 |
| Web：`npx tsc --noEmit` / `npm run build` | 均退出 0；Next.js 16.2.12 生产构建成功 |
| `$PY -m ruff check packages apps ...` / compileall / git diff --check | 退出 0；新增源码和原有代码均通过检查 |
| `$PY -m pip wheel --no-deps --no-build-isolation packages/core --wheel-dir /tmp/suwen-native-dist` | 构建成功；安装包实际包含 6 个 SKILL.md 和 Bridge/Profile |
| `docker compose -f compose.app.yml config --quiet` | 本机缺少生产 runtime.env 时拒绝；在临时目录使用不含密钥的 runtime.env 验证同一编排，退出 0 |

PG 命令实际附带 `INTEGRATION=1 APP_ENV=dev REGISTRATION_MODE=open PUBLIC_REGISTRATION=true`，
源测试数据库分别使用 `DATABASE_URL=postgresql+asyncpg://edu_app:edu@127.0.0.1:44780/native_test`
和管理员 `MIGRATION_DATABASE_URL=postgresql+asyncpg://postgres:native-test-only@127.0.0.1:44780/native_test`。
此端口/密码仅属于本轮临时容器，结束后移除，不是服务器数据库的连接信息。需要真实向量的
命令还附带 `EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:29530`。

失败记录与处理：

- 新增原生集成测试发现重复 resume 已打开 Session，以及 AnyIO lifespan 在不同任务退出；
  已分别改为每个进程只恢复一次、由单一后台任务管理标准 MCP 服务生命期。
- 新增撤销测试原先在进程句柄已清空但清理尚未结束时断言归档；现等待同一关闭任务完成，
  验证失效进程、临时文件和内存归档均清理。没有绕过持久代际检查。
- preferences 单测旧 FakeSession 不包含事务能力；其纯 upsert 夹具已隔离事务调用，并用真实
  PG/native MCP 证明偏好改变只撤销依赖画像的会话，无关会话保留。
- 无 Milvus 连接时，一项 Memory 聊天回归失败；在干净 `c71d6c6` worktree 中也复现同一失败。
  接通真实 3.0.7 后原测试不改断言，6 项全部通过。没有将失败隐藏成通过。
- 离线 Prompt 评测默认必须保持历史基线；新任务由 Settings 选择 edu-v3，离线默认保留 edu-v1，
  历史版本和不可变摘要不改写。
- 显式开启现有在线模型，运行一次真实模型 + 原生 Skill/MCP + 临时 PG 课程 smoke；180 秒
  后 `HARNESS_TIMEOUT`，整组 1 failed / 3 deselected。未取得完成回答或可核验自主组合结果，
  不宣称真实模型质量、调用数、费用或效果提升；正常回归使用控制 ModelGateway，不付费。

交付边界：新代码未部署到服务器，未执行 Schema 变更；服务器原有演示数据和服务保持。
安装包构建及编排验证不等同于 ARM64 新镜像实机运行或真实浏览器验收。新插件配置来自同版
官方源码并由真实 Runtime 执行；未做旧镜像读取新扩展归档的回退演练。原生 SDK 自身仍负责
Compaction/Session 格式；删除 Memory 不删除原始聊天，已发送的流式文字及外部 MCP 客户端
保留的数据无法追回。共享 Native cwd 只保留空目录，私有会话文件在关闭后清理。

关键源码：`harness/runtime_manager.py`、`harness/gateway.py`、`harness/bridge.mjs`、
`harness/education.patch.yml`、`harness/mcp_server.py`、`harness/tool_policy.py`、
`education/mcp.py`、`education/prompt_versions/edu-v3.json`、六个 `harness/skills/*/SKILL.md`；
API 的 `mcp.py`、`learning_data.py`、`harness_runtime.py`、`memory_context.py` 和 preferences；
Web timeline、MCP 同源代理及 Worker 依赖注入。没有引入第二套 Agent Runtime 或数据库。


## bb7a1ea 审查补修

本节记录对 `bb7a1ea0be22bf85be33abf128151372e5a8a705` 的补修；上节为此前集成记录。
用户提供的审查附件已完整读取。本轮没有新增 Runtime、MCP 工具、Skill 或数据库结构，
未调用付费模型，未部署服务器、修改简历或处理历史用户数据。

### 确认的问题与修改

1. **入场与压缩事件冲突**：原生任务入场发 `kind=context,state=...`，压缩却发同名
   `kind=context,status=...`。QA SSE 前面的分支直接读取 state，触发 KeyError；任务 SSE
   的前置分支吞掉压缩进度。现在压缩单独使用 `kind=compaction`，保留 context 入场语义；
   两个消费者接收同一 node_update/compaction 协议，不修改原生 Session 文件或 Compaction。
2. **Worker 缺少时钟依赖**：`LearningData` 明确接收 Redis 和 Settings，API、公开 MCP 与
   ARQ Worker 均注入同一业务 Redis。到期复习继续复用已有今日队列，计划安排继续使用
   timectl；不再依赖可变的 HTTP request 属性。用户身份、课程过滤和只读语义保持。
3. **回收时锁住所有会话**：回收先取快照，在锁外验证，在锁内核对同一条目/空闲状态/最近
   使用时间，再移出注册表；关闭进程在锁外执行。lease 的替换和容量淘汰也采用相同方式。
   正在关闭的实例继续占用容量，关闭任务有明确所有权，重复取消或应用退出不会遗弃它。
   校验期间已复用/替换的条目不会被旧结果驱逐。关闭失败记录错误并保留容量，避免假定进程
   已退出。现有 PostgreSQL 分布式锁、fencing 和 Memory 代际检查不变。
4. **重复通知与依赖声明**：直接声明 jsonschema>=4.20,<5，部署约束继续固定4.26.0。
   原生执行用按处理函数身份限域的 ContextVar 收集可信业务 delta，保留子 Agent 的独立预取进度；由通过 post-execute 检查的单一工具完成事件
   发布；Host 和 MCP 都只保留一组 running/done。MCP 保留真实名称/来源、debug 和已验证
   evidence/citation；协议失败不会把捕获的证据作为成功结果发布。宿主预取不受影响。

真实链路：`原生模型调用 → /authorize → Host / 官方 MCP Client → EducationTools 原 handler`
`→ TaskEvidence / Memory 登记 → 捕获业务 delta → /tool-event 再核验 → 一个 SSE 工具节点`。
仅 Python 进度事件更名；原生 SDK/Runtime 仍为0.2.2rc2，MCP仍为1.30.0，DB head仍为0052。

### 风险复现与实际验证

在干净的 bb7a1ea worktree 中复制本轮 QA SSE 压缩回归，运行真实 SDK、临时 PostgreSQL
和可控 ModelGateway。第二轮原生 Compaction 到达 QA SSE 时复现 `KeyError: 'state'`，
客户端收到 GENERATION_FAILED，缺少 done：**1 failed、2 deselected、5 warnings，13.15秒**。
因此此次错误是实际运行期缺陷，不只是重复分支的静态推测。

修复后结果如下。各组独立运行，重复测试不相加冒充独立样本：

| 命令 / 范围 | 实际结果 |
| --- | --- |
| `$PY -m pytest tests/unit -q --disable-warnings --maxfail=1` | 1194 passed，25 skipped，10 warnings，173.50秒 |
| `$PY -m pytest tests/unit/test_runtime_manager_reaping.py tests/unit/test_native_extensions.py tests/unit/test_native_agent_tasks.py tests/unit/test_harness_boundaries.py -q --disable-warnings --maxfail=1` | 48 passed，52.90秒；包含锁外关闭/验证、容量保留、过期验证不驱逐新 turn、关闭任务取消，以及原生 SDK/MCP/Skill/压缩/边界 |
| PG：`test_native_stream_review.py test_tutor_async.py test_native_mcp_memory.py`（首次三项补修回归） | 10 passed，1 skipped，11 warnings，59.92秒；skip 为需要显式付费开关的 live smoke |
| PG：`test_native_stream_review.py`（再加入真实教材引用回归） | 4 passed，8 warnings，43.76秒；两个 SSE 消费者六轮原生压缩、真实 ARQ MCP 时钟、真实 PG 来源核验与引用卡片 |
| PG：`test_memory_context.py test_harness_recovery.py test_plan_publication.py test_agent_collaboration.py test_plan_memory_prefetch.py` | 35 passed，3 warnings，157.98秒 |
| PG：`test_native_stream_review.py test_agent_collaboration.py`（处理函数限域后的复查） | 6 passed，10 warnings，90.97秒 |
| Web：`npm run test:unit -- components/chat/__tests__/timeline.test.tsx` | 5 passed；Web 源码未改，复测既有来源/压缩显示契约 |
| Ruff / compileall / git diff --check / scripts/check_docs.py | 均退出0；12份正式文档通过检查 |
| `$PY -m pip wheel --no-deps --no-build-isolation packages/core --wheel-dir /tmp/suwen-review-dist` | 构建成功，包含直接 jsonschema 依赖声明；没有升级现有 SDK |

`PY=/home/shunw/miniforge3/envs/eduagents/bin/python`，
`LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib`。PG 命令附带
`INTEGRATION=1 APP_ENV=dev REGISTRATION_MODE=open PUBLIC_REGISTRATION=true`；实际临时源为
`DATABASE_URL=postgresql+asyncpg://edu_app:edu@127.0.0.1:44795/review_test` 和
`MIGRATION_DATABASE_URL=postgresql+asyncpg://postgres:review-test-only@127.0.0.1:44795/review_test`。
应用角色非超级用户/NOBYPASSRLS，每组创建自己的临时库及 Redis；不是生产连接。

新测试没有 Mock 原生 MCP Client、Skill 加载或 Compaction。可控模型只提供确定性 Tool Call；
引用回归的教材/父子 Chunk 来自真实 PG，检索候选受控，仍经过原有来源权限/版本/引用核验。
它不用于声称检索质量提升。ARQ 回归使用真实 Worker、共享 Redis 和真实原生 MCP 调用，
虚拟时钟推进60天，验证复习时间与计划日历，并正常完成 Tutor 提交。

### 遗留边界

审查附件将此前180秒在线 smoke 超时归因为多轮推理累计；已有记录没有足够的逐请求/工具
时间数据证明该根因，也不能仅因控制网关测试较快就排除在线链路问题。本轮保持原超时配置，
未重试付费模型；原 smoke 尚未成功的状态保留，不宣称已修复其根因。

当前补丁只完成源码和回归；尚未部署 cpu1。无 Schema 迁移，不清理旧归档或原始聊天。
原生 Session 文件、模型计费/权限、Memory 代际和正式计划/测验的提交机制保留。


## 在线验证与 cpu1 部署完成

实际部署源码为 `054859c78f0e5f426a72e99b563cecee95439717`。新增计时包装的3项单元回归通过；
真实在线 SDK + Skill/MCP smoke 为1 passed / 4 deselected，48.11秒，未复现历史180秒超时。
cpu1 新 ARM64 镜像构建140.52秒；验证API聊天15.729秒、同会话追问1.270秒；
正式API从验证进程归档恢复同一Session为3.605秒，教材oneOf问答12.019秒、3条引用保存并可打开。
正式API/Worker/Web全部切换到054859c78f0e镜像，ready及Web同源代理200，Schema仍0052。

初次MCP Client/Server职责正向引用测试实际失败：当前授权教材无职责原文，
18.825秒完成后insufficient_evidence拒答。保留该案例，没有放宽来源校验。
原有12组业务表、23条Harness归档哈希在部署与smoke后一致。完整逐请求耗时、实际物理用量、
命令、回滚和未覆盖边界见 [native-live-deployment.md](native-live-deployment.md)。
此前未部署/在线未成功的描述是当时状态；历史超时根因仍不能从这次成功反推。
