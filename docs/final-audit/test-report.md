# 实际测试报告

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
