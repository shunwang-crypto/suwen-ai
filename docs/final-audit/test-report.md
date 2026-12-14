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
