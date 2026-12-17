# 苏问 AI 课堂

苏问 AI 课堂是一个个人开发和维护的 AI 学习助手。它以课程资料和正式学习证据为基础，把教材混合检索问答、学习计划生成与排课、分级辅导、作答核验和间隔复习整合在同一门课程闭环中。

## 核心能力

- **教材混合检索与问答**。支持导入教材 PDF、讲义、笔记、Office 文档或网页。PDF 采用分层 CPU 解析：普通文字页走轻量字号感知路径（保留标题层级，0 模型调用），扫描页、复杂表格与数学公式页调用独立进程的 MinerU 4.4.6（ONNX Basic，纯 CPU 无 GPU 默认依赖），视觉模型仅按需用于复杂图表补充或解析失败兜底。检索采用 **Qwen3-Embedding-0.6B**（1024 维，严格区分带官方检索指令的 Query 与无前缀 Document）配合 **Milvus 原生 BM25**（Jieba 分词 + `SPARSE_INVERTED_INDEX`），经 RRF 融合与 PostgreSQL 发布版本/权限复核，回答附带可打开的教材段落。
- **学习计划**。DeepSeek Harness 原生运行时（固定 SDK `0.2.2rc2`）根据授权课程资料、正式学情与预取学习记忆生成教学活动；服务端确定性校验先修关系、每日预算和引用，经学生确认后落库。可选 `team` 模式启用独立研究、规划和审查子会话协作。
- **练习、分级辅导与学情闭环**。支持题目校对、独立作答、主观题短事务评分与申诉重放，以及 ARQ 异步分级辅导。仅已核验的真实作答、到期复习与最终核验评估可进入统一证据入口更新 BKT 掌握度与 FSRS 复习调度。
- **学习记忆**。从对话与辅导中异步提取带来源消息、逐字原话与课程边界的观察（`LearnerInsight`），按当前课程与语义/词法混合召回；用户可随时纠正、暂停或删除，撤销后精准失效受影响会话代际而不篡改正式 BKT/FSRS 记录。

## 快速开始

环境要求为 Linux 或 WSL、Python 3.12、Node.js 22、GNU Make、`flock`，以及 PostgreSQL 18、Redis 8 和 Milvus 3.0.7。已有依赖服务时，在 `.env` 中配置连接地址；也可按[容器启动依赖服务](docs/development.md#依赖服务)启动本地基础设施，或按[Linux 服务器部署](docs/development.md#linux-服务器部署)运行完整容器化栈。

~~~bash
git clone --branch course-learning https://github.com/shunwang-crypto/suwen-ai.git
cd suwen-ai
python3.12 -m venv .venv
source .venv/bin/activate
export PY_ENV="$VIRTUAL_ENV"

test -f .env || cp .env.example .env
make install
npm --prefix apps/web ci
make migrate
~~~

- **离线/开发体验（默认）**：`.env.example` 默认 `GATEWAY_MODE=stub`、`EMBEDDING_MODE=stub`，无需外部密钥即可首次启动；执行 `make PY_ENV="$VIRTUAL_ENV" seed` 可导入演示教材并打印演示账号。
- **真实模型与本地 Embedding**：在 `.env` 中设置 `GATEWAY_MODE=live` 与 `DEEPSEEK_API_KEY`（默认使用关闭思考的 `deepseek-flash`）；拉取 `ollama pull qwen3-embedding:0.6b` 后设置 `EMBEDDING_MODE=ollama`（自动映射到独立向量集合 `eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1`，禁止与旧模型混用向量空间）。若需本地 CPU 解析扫描件/复杂表格/公式 PDF，可按 `compose.mineru.yml` 启动独立 MinerU Basic 服务并设置 `MINERU_API_URL=http://127.0.0.1:18600`。详见[模型模式](docs/development.md#模型模式)与[独立 Embedding 与 MinerU 解析服务](docs/development.md#独立-embedding-服务)。

在三个终端分别启动 API、Worker 和 Web：

~~~bash
source .venv/bin/activate
make PY_ENV="$VIRTUAL_ENV" api
~~~

~~~bash
source .venv/bin/activate
make PY_ENV="$VIRTUAL_ENV" worker
~~~

~~~bash
npm --prefix apps/web run dev
~~~

启动后访问 [课堂界面](http://127.0.0.1:3000)、[API 文档](http://127.0.0.1:8000/api/docs)或[就绪检查](http://127.0.0.1:8000/api/health/ready)。

## 真实评测与实验记录

以下数据均来自仓库内已保存的实测记录，严格区分**当前部署方案（Qwen3-Embedding-0.6B + Milvus 原生 BM25 + MinerU Basic CPU）**与**历史基线（BGE-M3 / 本地 Ollama 4B 等）**。检索指标中的**章节/指定原文命中率（Hit@K / MRR）仅衡量候选召回排序，不等同于完整 Chunk Recall@K 或最终模型回答准确率**。

### 1. 当前方案实测（4 vCPU ARM64 服务器，无 GPU）

| 评测项 | 实验条件与样本量 | 实测结果 | 失败样本与局限性 |
| --- | --- | --- | --- |
| Embedding 升级同语料配对检索 | 同一 3,428 子块语料（25 份文档），Candidate-K=64、Final-K=8，关闭 Rerank 与本地引文选择；对比旧 `bge-m3:latest` 与当前 `qwen3-embedding:0.6b`（带官方 Query 指令）。样本：《动手学深度学习》15 道章节题 +《高等数学》29 道章节题（其中 14 题含原文提示）。 | D2L 15 题章节 `Hit@8`：Dense `14/15 → 15/15`（`MRR@8` `0.9333 → 1.0000`），Hybrid RRF `14/15 → 15/15`（`Hit@3=15/15`，`MRR@8` `0.9333 → 0.9667`）；高数 29 题 Hybrid 章节 `Hit@3` `28/29 → 29/29`（`MRR@8` `0.9368 → 0.9655`），14 题原文提示 `Hit@3` `13/14 → 14/14`（`MRR@8` `0.9048 → 0.9643`）。 | 仅评估指定章节与标注提示片段命中，无全语料完整 Chunk qrels（不计算完整 Recall/nDCG），未测该组题目的端到端模型回答准确率；4 核 CPU 上 Qwen3 单次检索 P50（约 172–198 ms）慢于原 BGE-M3（约 114–148 ms）。详见[五维升级报告](docs/final-audit/mineru-qwen3-upgrade-20261215.md)。 |
| PDF 分层解析与后台入库并发代价 | 4 类单页 PDF + 6 页纯文字/4 页综合复杂 PDF 端到端入库；后台循环入库 4 页复杂 PDF 期间，前台并发 10 次混合检索与 3 轮在线聊天（2 道课内题 + 1 道超纲拒答题）。 | 普通文字页轻量路径 `2.88 ms/页`（保留 `# / ##` 标题）；复杂表格/公式/扫描页由 MinerU Basic 纯本地 CPU 完成结构化提取（`2.07–6.13 s/页`，0 外部视觉 API 调用）。空闲检索 P50 `191.59 ms`；后台复杂 PDF 入库满载期间检索 P50 升至 `1967.38 ms`。 | 新方案在空闲与后台入库各 3 次在线聊天中，**各出现 1 次 `HARNESS_PROTOCOL_ERROR`（成功 2/3，归因未验证）**；成功样本仅通过来源可解析/章节匹配/拒答代理检查，原文支持标注数为 0（真实答案支持准确率未测量）；历史进程名内存求和不作为容器真实 cgroup 峰值。详见[五维升级报告](docs/final-audit/mineru-qwen3-upgrade-20261215.md#维度-5后台持续入库期间的在线检索在线聊天sse延迟与引用准确性)。 |
| 课程资料扩容前后配对检索（AI Agent + 数学讲义） | 同一单用户环境先后通过正式入库链路新增 7 份 AI Agent 文档（点数 `3428 → 3766`，22 题 × 3 路径 × 3 轮 = 396 次检索）与 2 份线代/概率讲义（点数 `3766 → 3914`，`v2.jsonl` 60 题中 54 道可答题 × 3 路径 × 3 轮 = 1080 次检索）。 | AI Agent 新增 14 题指定原文 RRF `Hit@8=14/14`（`MRR@8=0.7917`），原有 8 题 RRF `Hit@8=8/8`（`MRR@8=0.9375`）；数学原有 29 题与新增 25 题 RRF 章节 `Hit@3` 分别为 `29/29` 与 `25/25`（`MRR@8` `0.9655` / `0.9800`），原文提示 `Hit@3` 分别为 `14/14` 与 `25/25`。全部 1476 次检索 0 路由/越权错误。 | 扩容带来相似候选竞争与后台 CPU 争用：`new04`（中文提问匹配英文 JSDoc）在 BM25-only 未进 Top-8（排第 9，RRF 排第 3）；`old01` 在 Dense 中由第 1 后移至第 5；`q27` 在 BM25 中由第 2 后移至第 6；`q40` 在 RRF 中排第 2；两份数学讲义后台入库满载期间（整机 CPU P50 `99.88%`）前台检索 P50 从 `200.74 ms` 升至 `3104.11 ms`（n=14）。本轮未调用付费聊天模型，不报告最终回答准确率。详见[扩容试用实录](docs/final-audit/mineru-qwen3-upgrade-20261215.md#六同一用户新增-ai-agent-教材后的真实试用)。 |

### 2. 专项机制与历史基线记录

| 场景 | 实验条件与样本量 | 已记录结果与局限性 |
| --- | --- | --- |
| 计划交付架构对照（DeepSeek Flash） | 同一 `deepseek-flash`（关闭思考）、SDK `0.2.2rc2`、`edu-v2` 提示词与 4 道自编计划题，每组每题运行 1 次。 | 直接生成完整计划 `1/4` 同时通过程序约束与明确要求覆盖；单次活动生成+程序排课与默认 Guided Harness 均为 `4/4`（Guided 含 3 次工具/校验返工，中位耗时 `9.86 s` vs 直接生成 `4.29 s`）。同模型匿名裁判对三组均判 `4/4`，说明仅靠模型裁判会漏检结构违规。样本量仅 4 题，用于契约回归。[逐题记录](eval/results/coverage-and-retrieval.json) · [复现说明](docs/development.md#deepseek-flash-计划对照) |
| 计划确认崩溃恢复与学习证据审计 | 计划恢复：真实 SDK + 隔离 PG，注入保存失败并重启后并发两次确认。证据审计：4 门自编课程各 18 项端到端检查（共 150 次已入账 LLM 调用）。 | 并发重放返回同一计划 ID、仅落库 1 份计划且恢复阶段新增 `0` 次模型调用（[集成测试](tests/integration/test_harness_recovery.py)）。4 门课程 20 条掌握度变更全部可追溯至真实作答或到期复习（[脱敏摘要](eval/results/course-learning.json)，衡量工作流一致性而非真实学生教学增益）。 |
| Memory 生命周期与局部 qrels 历史基线 | Memory：22 个含删除/裁剪/跨课隔离/纠正的合成用例。局部 qrels：历史 `BGE-M3` 下对 `dl12` 单题 11 个已标注正例测试（非全教材完整标注）。 | Memory 合成回归 `22/22` 通过（误召回 `0`，[评测记录](eval/results/memory-lifecycle-and-context-20261213.json)，不代表真实语义召回率）。历史 `BGE-M3` 在 `dl12` 局部 qrels 上候选 `Recall@64` 最高 `3/11`、截断后 `Recall@8=0`（[记录](eval/results/agentic-rag-dl12-qrels.json)），说明章节命中不等同于完整机制证据召回。 |
| 历史合成语料检索消融（旧 BGE-M3 基线） | RTX 5060 Laptop，旧 `BGE-M3` 向量，3 本合成教材共 60 题（54 道可答题）。 | 纯向量到混合检索，指定来源排第 1 从 `41/54` 升至 `48/54`，`MRR` 从 `0.8500` 升至 `0.9290`。属于迁移至 Qwen3 前的历史基线，保留复现命令与对照。[复现方式](docs/development.md#历史实验本地-ollama-生成引文选择与-bge-m3-基线) |
| 全量自动化工程回归 | 隔离 PostgreSQL 18 / Redis / 真实 Milvus 3.0.7 / 原生 SDK `0.2.2rc2`，受控模型网关（0 付费调用），加 0052 Schema 清理验证。 | S7 全量：后端单测 `1165 passed`、集成 `381 passed`（另有 `28 skipped` 按条件未启用，不计通过）、迁移 `28 passed`、前端 `196 passed` + `tsc`/`eslint`/构建通过；后续 Embedding/解析与 0052 专项回归独立验证通过。受控桩测试仅验证工程契约，Agent/Prompt 控制评测烟雾测试未通过质量晋升门槛，不宣称模型效果提升。[测试报告](docs/final-audit/test-report.md) |

## 系统架构

Next.js 提供同源 Web 界面；FastAPI 负责认证、PostgreSQL 行级安全（RLS）权限边界、业务状态机与 SSE 流；ARQ Worker 异步执行文档摄取、题目提取、反思记忆、辅导、报告与清理；MinerU Basic 以独立进程/容器提供 CPU 结构化 PDF 解析；聊天附件在独立子进程中解析，不在 FastAPI 请求线程内直接解析文档。PostgreSQL 18 保存权威业务数据、账本与 Harness 检查点（当前 Alembic 单一 head 为 `0052`），Redis 8 负责任务队列、限流、供应商配额协调与 L1 缓存，Milvus 3.0.7 负责教材 HNSW Dense + 原生 BM25 混合检索以及独立 Dense-only 语义答案缓存。DeepSeek Harness SDK `0.2.2rc2` 是唯一正式 Agent/工具循环，宿主负责工具授权、确定性校验与模型网关计账；正式依赖不包含 LangGraph 或 Qdrant（仅保留于离线历史迁移工具）。

| 路径 | 职责 |
| --- | --- |
| `apps/web` | Next.js 学生、教师与管理界面 |
| `apps/api` | FastAPI 鉴权、RLS 会话、业务路由、状态机与 Harness 宿主接入 |
| `apps/worker` | ARQ 异步文档摄取、记忆反思、题目识别、辅导、导出与恢复扫描 |
| `packages/core` | Harness 桥接与子会话协作、分层文档识别、Qwen3/BM25 检索、模型网关、BKT/FSRS 算法 |
| `deploy`、`compose.*.yml` | 后端、Web、Milvus、Ollama Embedding 与 MinerU Basic CPU 容器编排 |
| `alembic`、`scripts`、`tests`、`eval` | 数据库迁移（`0001`–`0052`）、向量重编码与对账脚本、单元/集成/迁移测试及评测套件 |

## 文档导航

- **核心设计文档**：[系统架构](docs/architecture.md) · [API 契约](docs/api-contract.md) · [数据模型](docs/data-model.md) · [开发与评测指南](docs/development.md)
- **审计、迁移与实测档案**：[整改状态表](docs/final-audit/status.md) · [最终运行架构边界](docs/final-audit/architecture.md) · [完整测试报告](docs/final-audit/test-report.md) · [迁移与回滚说明](docs/final-audit/migration-and-rollback.md) · [服务器迁移实录](docs/final-audit/server-migration-20261214.md) · [MinerU + Qwen3 升级与扩容实测](docs/final-audit/mineru-qwen3-upgrade-20261215.md) · [34 条源码学习链路](docs/final-audit/learning-index.md)

## 分支说明

| 分支 | 用途 |
| --- | --- |
| `main` | 稳定基线入口 |
| [course-learning](https://github.com/shunwang-crypto/suwen-ai/tree/course-learning) | 当前冻结维护版本（含原生 Harness、Milvus 原生 BM25、MinerU Basic CPU 分层解析、Qwen3-Embedding-0.6B 与完整审计档案） |
| [langgraph](https://github.com/shunwang-crypto/suwen-ai/tree/langgraph) | 迁移到 DeepSeek Harness 之前的历史 LangGraph 归档分支 |
