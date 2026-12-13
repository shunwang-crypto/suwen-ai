# 苏问 AI 课堂

苏问 AI 课堂是一个个人开发和维护的 AI 学习助手。它以课程资料和学习证据为基础，把教材问答、学习计划、分级辅导、作答和复习放在同一门课程中。

## 功能

- **教材问答**。导入教材、讲义、笔记或网页，支持 BGE-M3 稠密召回、关键词检索和 RRF 融合。回答附带可打开的教材段落。
- **学习计划**。DeepSeek Harness 根据课程资料和作答证据生成教学活动。服务端校验先修关系、时长和引用，学生确认后保存。可选研究、规划和审查 Agent 协作。
- **练习与辅导**。支持题目校对、独立作答和分级提示。已核验的作答及复习记录驱动 BKT 掌握度和 FSRS 调度。
- **学习记忆**。按当前问题召回有来源和时间的历史观察。用户可以纠正、暂停或删除记忆。

## 快速开始

环境要求为 Linux 或 WSL、Python 3.12、Node.js 22、GNU Make，以及 PostgreSQL、Redis 和 Milvus。已有依赖服务时，在 `.env` 中配置连接地址。也可以使用[容器启动依赖服务](docs/development.md#依赖服务)，或按[Linux 服务器部署](docs/development.md#linux-服务器部署)运行完整应用。

~~~bash
git clone https://github.com/shunwang-crypto/suwen-ai.git
cd suwen-ai
python3.12 -m venv .venv
source .venv/bin/activate
export PY_ENV="$VIRTUAL_ENV"

test -f .env || cp .env.example .env
make install
npm --prefix apps/web ci
make migrate
~~~

需要调用真实模型时，在 `.env` 中设置 `GATEWAY_MODE=live` 和 `DEEPSEEK_API_KEY`。默认使用关闭思考的 DeepSeek Flash。

在两个终端中运行以下命令，分别启动 API 和 Worker。

~~~bash
source .venv/bin/activate
make PY_ENV="$VIRTUAL_ENV" api
~~~

~~~bash
source .venv/bin/activate
make PY_ENV="$VIRTUAL_ENV" worker
~~~

在第三个终端启动 Web。

~~~bash
npm --prefix apps/web run dev
~~~

访问 [课堂界面](http://127.0.0.1:3000)、[API 文档](http://127.0.0.1:8000/api/docs)或[就绪检查](http://127.0.0.1:8000/api/health/ready)。示例配置默认使用确定性开发模型响应，首次体验可执行 `make PY_ENV="$VIRTUAL_ENV" seed`，终端会打印演示账号。[模型和 Embedding 配置](docs/development.md#模型模式)

## 评测

| 场景 | 已记录结果 | 范围 |
| --- | --- | --- |
| 教材检索消融 | 纯向量到混合检索，正确来源排第一从 41/54 到 48/54，MRR 从 0.8500 到 0.9290。 | 三本合成教材的 54 道可答题。[语料与复现方式](docs/development.md#教材检索与-ollama) |
| 计划交付对照 | 直接生成 1/4 同时通过程序约束和目标覆盖检查，单次生成活动后由程序排课和 Guided Harness 均为 4/4。 | 同一 DeepSeek Flash 和四道自编题。[逐题记录](eval/results/coverage-and-retrieval.json) · [复现方式](docs/development.md#deepseek-flash-计划对照) |
| 计划保存恢复 | 注入一次保存失败并重启 API 运行时。两次并发确认返回同一计划 ID，只保存一份计划，恢复阶段增加 0 次模型调用。 | 原生 SDK、隔离 PostgreSQL 和可控模型响应。[集成测试](tests/integration/test_harness_recovery.py) |
| 学习证据审计 | 20 条掌握度变更均能追溯到真实作答或复习。 | 四门自编课程的端到端验证。[评测数据](eval/results/course-learning.json) |

检索实验的命令、课程问答回归和并发重放故障测试见[开发与评测指南](docs/development.md)。

## 架构

Next.js 提供 Web 界面，FastAPI 负责 API 和权限，ARQ Worker 处理资料摄取等后台任务。PostgreSQL 保存业务数据与 Harness 检查点，Redis 提供队列、限流和缓存，Milvus 使用 HNSW Dense 与原生 BM25 全文检索，经 RRF 融合。Harness 通过领域工具访问资料和学习状态，模型调用由统一网关处理。旧 Milvus 索引按[原生 BM25 迁移步骤](docs/development.md#milvus-原生-bm25-迁移与回滚)切换。

| 路径 | 职责 |
| --- | --- |
| `apps/web` | Next.js 用户界面 |
| `apps/api` | FastAPI、业务服务、权限与事务 |
| `apps/worker` | 摄取、资料识别、报告和清理任务 |
| `packages/core` | Agent、检索、模型网关和学习算法 |
| `alembic`、`tests`、`eval` | 数据库迁移、自动化测试和评测 |

## 文档

- [系统架构](docs/architecture.md)、[API 契约](docs/api-contract.md)、[数据模型](docs/data-model.md)
- [开发与评测](docs/development.md)

## 分支

| 分支 | 用途 |
| --- | --- |
| `main` | 默认体验入口，提供当前版本的代码、文档和评测记录 |
| [course-learning](https://github.com/shunwang-crypto/suwen-ai/tree/course-learning) | 课程功能开发 |
| [langgraph](https://github.com/shunwang-crypto/suwen-ai/tree/langgraph) | 迁移到 DeepSeek Harness 之前的最后一个 LangGraph 版本 |
