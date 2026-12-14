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
