# 开发与评测

本文涵盖环境搭建、模型配置、测试和评测复现。首次使用可从 [README 快速开始](../README.md#快速开始)进入。

## 当前工作环境：统一使用服务器

2026-12-14 将工作环境统一迁移到 `cpu1`（4 核 ARM64 Neoverse-N1、约 24 GiB 内存、无 GPU），并于 2026-12-15 完成文档解析、Embedding 模型与数据库废弃结构的收口升级：
- **当前运行栈**：PostgreSQL 18（Alembic 单一 head `0052`）、Redis 8、Milvus 3.0.7（HNSW Dense + Jieba 原生 BM25）、Ollama **`qwen3-embedding:0.6b`**（1024 维，严格区分带官方检索指令的 Query 与无前缀 Document）、独立容器 **`MinerU 4.4.6` ONNX Basic**（纯 CPU 分层 PDF 解析，普通文字页走轻量字号感知路径，复杂表格/公式/扫描页走 Basic 结构化提取，视觉 API 仅作图表按需补充与失败兜底）、FastAPI API、ARQ Worker 和 Next.js Web 均在服务器运行。
- **清理与资源边界**：本机旧服务及专用数据卷已清理；服务器不部署本地 Chat 模型（原 `qwen3:4b` 容器与模型卷已删除，`OLLAMA_CHAT_MODEL=`、`RETRIEVAL_LOCAL_EVIDENCE=false`）；旧 `bge-m3:latest` 权重及旧 BGE Milvus 集合已在全量重编码并校验无漂移后清理，运行环境仅保留单一默认 Embedding 模型 `qwen3-embedding:0.6b`；全部容器不设 CPU / 内存硬配额。当前只保留一个有效应用账号，服务器设置 `REGISTRATION_MODE=closed`。
- **档案记录**：初始服务器迁移记录见[服务器迁移实录](final-audit/server-migration-20261214.md)，当前生效的 MinerU + Qwen3 升级、五维配对实测及两次课程资料扩容实录见[升级与实测报告](final-audit/mineru-qwen3-upgrade-20261215.md)，0052 废弃表清理见[迁移与回滚说明](final-audit/migration-and-rollback.md)。

Windows 终端执行 `ssh -N -T suwen-tunnel` 后，浏览器访问 `http://localhost:13000`。
隧道关闭或重启电脑后重新执行即可。日常代码调试可用 VS Code
Remote-SSH 连接 `cpu1`；服务维护目录为 `/home/ubuntu/suwen-ai-app/current`。
本机 `.env` 已改为服务器转发地址，后面的本地依赖启动示例用于其他隔离开发环境，
本工作环境无需重新启动本机 PostgreSQL、Redis 或 Milvus。

## 环境

- Linux 或 WSL、Python 3.12、Node.js 22、npm、GNU Make 和 `flock`
- PostgreSQL 18、Redis 8、Milvus 3.0.7。旧 Qdrant 索引仅可作为离线迁移源，正式 API/Worker 不连接旧后端。
- DeepSeek Harness SDK `0.2.2rc2`。对应平台的 Python wheel 包含运行时
- 文件存储默认使用本地目录，可按配置接入 MinIO

激活 Python 3.12 虚拟环境后，设置 `PY_ENV`。以下命令在仓库根目录执行。

~~~bash
python3.12 -m venv .venv
source .venv/bin/activate
export PY_ENV="$VIRTUAL_ENV"
make env-check
~~~

已有 Python 3.12 环境时，把 `PY_ENV` 指向该环境的绝对路径。后续每个执行 `make` 的终端都使用同一个环境。

## 依赖服务

已有服务时，在 `.env` 设置 `DATABASE_URL`、`MIGRATION_DATABASE_URL`、`REDIS_URL` 和 `MILVUS_URI`。迁移连接需要建表及创建应用角色的权限，API 使用独立的应用角色。

使用容器启动一套开发依赖时，以下端口与 `.env.example` 一致。端口已占用时，可映射到其他端口并同步调整连接地址。

~~~bash
docker run -d --name suwen-dev-postgres \
  -e POSTGRES_USER=edu -e POSTGRES_PASSWORD=edu -e POSTGRES_DB=eduagents \
  -p 127.0.0.1:5432:5432 -v suwen-dev-postgres:/var/lib/postgresql/data postgres:18-alpine

docker run -d --name suwen-dev-redis \
  -p 127.0.0.1:6379:6379 -v suwen-dev-redis:/data redis:7-alpine redis-server --appendonly yes

docker compose -p suwen-ai-milvus -f compose.milvus.yml up -d --wait
~~~

首次启动时，用 `docker exec suwen-dev-postgres pg_isready -U edu -h 127.0.0.1 -d eduagents`
确认数据库已就绪。Redis 可使用 `docker exec suwen-dev-redis redis-cli ping` 检查。
Compose 使用 Milvus Standalone、内嵌 etcd（配置了单节点 `heartbeat-interval: 1`、`election-timeout: 5`）和持久化数据卷，默认仅在回环地址发布 19530 端口，不设置容器内存硬上限。

### 将 Milvus 放在独立服务器

将 `compose.milvus.yml` 放到服务器上的独立目录并执行上述 Compose 命令。同机的 API 和
Worker 使用 `MILVUS_URI=http://127.0.0.1:19530`。应用在另一台机器上时使用私网连接，
或者保持 Compose 的回环绑定。下面的命令把服务器端口转发到应用所在环境。

~~~bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:19530:127.0.0.1:19530 deploy@server
~~~

应用和 SSH 客户端运行在同一环境时，转发端口也使用 `MILVUS_URI=http://127.0.0.1:19530`。
已有认证的 Milvus 部署通过环境变量 `MILVUS_TOKEN` 提供令牌。

### 迁移已有 Qdrant 索引（离线兼容）

正式安装与主 CI 不安装 LangGraph/Qdrant。仅在已批准的冻结维护环境执行 `make install-legacy`，并使用 `scripts/legacy/` 工具。历史兼容测试使用 `make test-legacy`，不混入正式测试。旧表和旧索引在确认退役前保留。

1. 暂停 API 和 Worker 对源索引的写入，保持 Qdrant 可读，并保留当前的 Embedding 配置。
2. 用以下命令把已保存的稠密向量及元数据复制到新集合，并由 Milvus 重新构建原生 BM25。源连接默认取现有设置，也可通过
   `--source-url` 或 `--source-path` 显式指定。脚本逐批核对 ID、租户、知识库、文档及最终点数。

   ~~~bash
   python -m scripts.legacy.migrate_qdrant_to_milvus --target-uri http://127.0.0.1:19530 --target-collection eduagents_chunks_bm25_v2
   ~~~

3. 确认脚本输出 `verified`，用[只读对账命令](#常见故障)核对 PostgreSQL 和目标集合，再设置
   `VECTOR_STORE_BACKEND=milvus`、`MILVUS_URI` 和输出中的 `MILVUS_COLLECTION`，重启 API 和 Worker。
   确认就绪探针的 `checks.milvus` 为 `ok`，再在原有知识库验证检索与引用。

迁移不修改源集合及 PostgreSQL，答案语义缓存会在目标后端重新填充。回切之前，需要同步切换期间新增、删除或重建的资料索引。

### Milvus 原生 BM25 迁移与回滚

固定版本为 Milvus `3.0.7`、pymilvus `3.0.4`。真实服务器已验证 Jieba tokenizer、lowercase/stop
filter、`FunctionType.BM25`、`SPARSE_INVERTED_INDEX` 和 `BM25` metric。默认基础集合名为
`eduagents_chunks_bm25_v2`；Ollama 模式自动或显式绑定模型专属后缀（**当前默认 `qwen3-embedding:0.6b` 对应 `_ollama_qwen3_emb_06b_v1`**，历史 `bge-m3` 对应 `_ollama_bge_m3_v1`），配置层与 `MilvusStore` 均禁止跨向量空间混读写。旧集合不会原地改 Schema 或自动删除；`ensure_ready` 会拒绝旧 IP Schema，要求版本化迁移。
若同时切换 Embedding 模型（如从历史 BGE-M3 升级到当前 `qwen3-embedding:0.6b`），不能直接复用旧 Dense 向量，须停写并使用 `scripts/reencode_milvus_embeddings.py` 基于 PostgreSQL 当前已发布子块全量重编码至新版本集合（详见[升级报告](final-audit/mineru-qwen3-upgrade-20261215.md)）。下文命令保留**同一模型空间内（以当时 BGE-M3 为例）从旧 IP 集合升级到原生 BM25 集合**的历史操作记录。

迁移采用冻结写入，没有双写或增量追平。必须停止所有写入该集合的 API、Worker、后台 cron 和维护脚本，
包括宿主机运行的进程及另一套容器部署，等待在途任务退出；在切换配置、验证与回滚决定完成前保持停写。
ARQ 队列保留，恢复后继续执行。只暂停一个 Worker 或仅验证源点数不构成冻结。
脚本可反复检查指定容器和 PID 已停止，但操作者仍须完整列出所有写入方；它不能发现未登记的远程写入者。
以下变量必须替换为实际集合名、所有写入容器及同模型空间。远程 Milvus 场景应在写入方所在主机执行冻结检查。

~~~bash
docker compose -p suwen-ai-app -f compose.app.yml stop api worker
# 同时停止宿主机 API/Worker、cron、修复/重嵌入脚本；记录原配置和所有 PID。
python scripts/migrate_milvus_bm25.py \
  --uri http://127.0.0.1:19530 \
  --source eduagents_chunks_ollama_bge_m3_v1 \
  --target eduagents_chunks_bm25_v2_ollama_bge_m3_v1 --dimension 1024 \
  --rpc-timeout 120 \
  --writer-container suwen-ai-app-api-1 --writer-container suwen-ai-app-worker-1 \
  --receipt /tmp/bm25-migration.json
~~~

脚本复用现有 Dense，不调用 Embedding。相同维度并不能证明模型空间相同，迁移前需核对模型、权重摘要、
前缀策略及集合命名。脚本逐点验证 Chunk ID、tenant/kb/doc 顶层字段、全部 payload（含 parent_id、页码、
原文、表格/公式、版本）和 float32 Dense，并核对源在整个复制期间未变化。新 BM25 文本只取
heading_path 和子块正文，不使用模型生成的 context_prefix；Dense 的已有前缀策略保持不变。
VARCHAR 限制为 **65535 UTF-8 字节**，超长中文/表格/公式明确报错，迁移预检查在创建目标之前完成。
不截断原文或静默丢块；遇到超限须先按现有分块策略处理该文档，再重试到另一个新集合。

`verified` 后仍保持停写：运行 `scripts/check_vector_drift.py` 对 PG 和新集合逐点对账，
用真实业务查询验证引用、权限、删除与重建；保留旧配置与集合，更新 API/Worker 的同一份环境：

迁移批量扫描/写入的 RPC 超时默认为120秒，可通过 `--rpc-timeout` 增大。该参数独立于在线检索的
15秒 SDK RPC 超时和20秒单路期限。跨 SSH 的完整 Dense 批量响应曾超过旧30秒期限；可在 Milvus
所在主机执行迁移以减少传输，同时保留超时错误及源/目标校验，不能把超时当作成功。

~~~dotenv
VECTOR_STORE_BACKEND=milvus
MILVUS_COLLECTION=eduagents_chunks_bm25_v2_ollama_bge_m3_v1
MILVUS_RETIRED_COLLECTION=eduagents_chunks_ollama_bge_m3_v1
MILVUS_ANSWER_CACHE_COLLECTION=eduagents_chunks_ollama_bge_m3_v1_answers
~~~

答案缓存保持原 Dense-only 集合，按原 owner/kb_version、TTL 和清理机制工作；新 chunk 集合不改变缓存语义。
原文和 Dense 未改变的迁移不增加 kb_version；正常重建、富化仍执行已有版本检查和缓存失效。
删除文档/库/租户仍清理当前与显式 retired 集合；精确过期任务清理仅作用于该任务的当前点集。
修复和漂移审计支持新 Milvus 集合，缺失向量修复的 BM25 smoke check 使用原始文本。

回滚有两种情况。尚未恢复写入时，可恢复旧代码和旧配置，原集合仍完整。恢复写入后，旧集合可能缺少新增/
更新数据，不能直接回切：再次冻结所有写入方，从**当前 BM25 集合**复制到一个新的 IP 回滚集合，
复用 Dense，并用历史编码器重建旧稀疏权重，然后验证全部元数据和当前点集。

~~~bash
python scripts/migrate_milvus_bm25.py --rollback \
  --uri http://127.0.0.1:19530 \
  --source eduagents_chunks_bm25_v2_ollama_bge_m3_v1 \
  --target eduagents_chunks_rollback_v3_ollama_bge_m3_v1 --dimension 1024 \
  --answer-cache-source eduagents_chunks_ollama_bge_m3_v1_answers \
  --writer-container suwen-ai-app-api-1 --writer-container suwen-ai-app-worker-1 \
  --receipt /tmp/bm25-rollback.json
# 确认 verified 后，在独立旧代码 checkout/镜像中配置回滚 IP 集合和原答案缓存，再恢复服务。
~~~

切回代码基线为本次变更之前的 `06d8250`。旧代码没有显式答案缓存命名配置，`--answer-cache-source`
用独立 Dense-only Schema 将原答案缓存逐点复制到“回滚集合名 + _answers”，验证后再启动旧代码；
源没有答案缓存集合时省略该参数，旧代码会在新 Dense-only 答案集合重填缓存。缓存是可重建结果，
严禁把答案缓存作为 chunk 迁移源。失败时保留源与目标，保持停写并修复原因，不删除旧索引。

### 原生 BM25 的真实验证与配对评测（历史 BGE-M3 基线，2026-12-13）

~~~bash
EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  python -m pytest tests/unit/test_milvus_store.py tests/unit/test_retrieval_service.py -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  python -m pytest tests/integration -q
python -m eval.compare_bm25_retrieval \
  --receipt "$HOME/.local/share/eduagents/course-imports/d2l-zh/import.json" \
  --prepare --qdrant-uri http://127.0.0.1:6334 \
  --collection suwen_eval_bm25_20261213 --legacy-collection suwen_eval_ip_20261213 \
  --embedding-uri http://127.0.0.1:11435 --repetitions 2 \
  --output /tmp/bm25-comparison.json
~~~

最后一条命令的 Qdrant 连接仅用于读取**历史离线副本**中的原 Dense 和旧稀疏权重；四种检索实际
都运行在隔离 Milvus。已有 Milvus 双集合可省略 `--prepare` 并传 `--tenant-id`。临时集合名必须未使用。
评测未调用 LLM；质量对照共享每题一次真实 BGE-M3 Query Embedding；延迟实验每次都调用真实 Embedding。

2026-12-13，固定教材版本 `e6b18ccea71451a55fcd861d7b96fddf2587b09a`、20 文档、3374 子块、15 章节题，
Candidate-K=64、Final-K=8、RRF-k=60，关闭 Rerank 和本地引文选择。原始记录及逐阶段失败样本见
[服务器评测 JSON](../eval/results/bm25-native-server-20261213.json)及[本机 Milvus 对照](../eval/results/bm25-native-20261213.json)。

| 路径 | Hit@1 | Hit@3 | Hit@8 | MRR |
|---|---:|---:|---:|---:|
| 旧稀疏/IP | 13/15 | 14/15 | 14/15 | 0.8889 |
| 原生 BM25 | 13/15 | 14/15 | 15/15 | 0.9111 |
| Dense-only | 14/15 | 14/15 | 14/15 | 0.9333 |
| Dense + 原生 BM25 + RRF | 14/15 | 14/15 | 14/15 | 0.9333 |

GPU 异步计时题 dl12：旧 Sparse 排27、Dense 排31、原生 BM25 排6、RRF 排10，Final-K=8 时 RRF
仍漏掉该小节。召回阶段已命中，漏检发生在融合后的最终截断；未为单题改变融合权重或 Top-K。
只有章节/小节标签，没有完整相关 Chunk 标注，因此不计算 Recall@K。旧向量仅记录模型标签
bge-m3:latest，旧权重摘要未记录；当前 Query 模型 GGUF F16 摘要见 JSON，这也是复现限制。

顺序与并发各30次，逐题交替先后顺序，预热15题，请求并发度1，检索上限8。Milvus 在 WSL2/i7-14650HX
的12逻辑CPU环境（4 GiB 容器限制），远程 BGE-M3 在4 vCPU Neoverse-N1 主机（3 CPU/3 GiB 容器限制，
100% CPU）。顺序 P50/P95 为743.16/1740.14 ms，并发为881.77/2061.06 ms，均无失败或降级。
本次**没有测得端到端加速**：Embedding 和跨主机波动占主导，且最后部分样本与本机回归测试共享负载。
保留该结果与运行条件，不把并发结构上的可重叠性表述为性能收益。

随后在实际服务器本机重跑相同15题与条件：4 vCPU ARM Neoverse-N1，Milvus 3.0.7（4 GiB），
BGE-M3 CPU（3 CPU/3 GiB），临时评测容器使用生产后端镜像、pymilvus 3.0.4 和本次源码
（1 CPU/1.5 GiB），均通过回环地址连接。顺序 P50/P95 为148.75/216.13 ms，并发为144.58/185.47 ms，
各30样本，无失败或降级。此次观察到小幅降低，不能用30样本保证加速；线上 API/Worker 仍在运行。
四条路径的命中率与 MRR@8 与上表一致。完整逐阶段排名和耗时保存在服务器评测 JSON。

全量单元1025项通过，追加定向52项通过；实际服务器原生 BM25 测试11项通过；全量业务集成254项通过、
22项按环境条件跳过；前端186项及类型检查/ESLint通过；Python编译、Ruff、文档和 Alembic 单 head
`0043` 检查通过。后续迁移超时和独立答案缓存回滚的2项定向测试、Schema 就绪检查和迁移的2项测试通过。
首次集成回归中两条固定断言 Qdrant 的健康测试已改为所选后端，并补测 Milvus 不可达，重跑全量通过。

隔离3374点的版本化迁移已在本机和实际服务器逐点验证，重建 BM25 使用0次 Dense Embedding；新增/删除后再构建 IP 回滚集合
的真实测试已覆盖。当前远程业务集合为16点，仍有容器和宿主机两套写入方运行；本轮没有冻结线上服务、
迁移这16点或切换部署配置。执行实际切换时必须按上述完整冻结方案操作。

## 初始化与启动

~~~bash
test -f .env || cp .env.example .env
make install
npm --prefix apps/web ci
make migrate
~~~

在三个终端分别运行 `make api`、`make worker` 和 `npm --prefix apps/web run dev`。
Web 默认使用端口 3000，API 默认使用 8000。API 代理目标可通过 Web 的 `EDU_API_ORIGIN` 设置。
启动后访问 [API 就绪检查](http://127.0.0.1:8000/api/health/ready)。

执行 `make seed` 可以导入演示教材并创建开发账号。脚本会打印账号和生成的知识库 ID。

## Linux 服务器部署

使用 Docker Compose 2.30 或更新版本。应用容器使用 Linux 主机网络，API、Web 和数据服务的默认监听地址都是回环地址。
PostgreSQL 18、Redis 8 和 Milvus 使用持久化卷。API 和 Worker 共享 `objects/` 保存资料原件。

在部署目录的 `.env` 设置 `SUWEN_POSTGRES_PASSWORD` 和 `SUWEN_REDIS_PASSWORD`，再启动依赖。

~~~bash
docker compose -p suwen-ai-core -f compose.core.yml up -d --wait
docker compose -p suwen-ai-milvus -f compose.milvus.yml up -d --wait
mkdir -p objects
~~~

参照 `.env.example` 创建权限为 600 的 `runtime.env`。每行使用无引号的 `KEY=VALUE`，
连接 PostgreSQL 的回环端口 15432、Redis 的回环端口 16379 和 Milvus 的回环端口 19530。
保留迁移前的签名和加密设置，或为全新实例生成 `JWT_SECRET` 等密钥。
API 和 Worker 的 `DATABASE_URL` 使用 `edu_app`，`WEB_ORIGIN` 默认是 `http://127.0.0.1:13000`。

~~~bash
docker compose -p suwen-ai-app -f compose.app.yml build api web
~~~

全新数据库先执行迁移。将管理员 DSN 放进当前终端的 `MIGRATION_DATABASE_URL` 环境变量，
用一次性容器运行下列命令。迁移创建 `edu_app` 后，在 PostgreSQL 中用 `\password edu_app`
设置与 `runtime.env` 一致的应用口令。

~~~bash
docker compose -p suwen-ai-app -f compose.app.yml run --rm -e MIGRATION_DATABASE_URL api python -m alembic upgrade head
~~~

部署[独立 Embedding 服务](#独立-embedding-服务)与可选的 MinerU Basic 解析容器后，在 `runtime.env` 设置 `DEEPSEEK_API_KEY`。
DeepSeek Flash 处理文本生成与按需视觉兜底，Ollama `qwen3-embedding:0.6b` 在 CPU 服务中生成 1024 维检索向量（Query 自动添加官方英文检索指令，Document 保持无前缀原文），MinerU Basic 在独立容器中处理复杂表格、数学公式与扫描 PDF 页面。切换 Embedding 模型时必须重建对应版本化集合，禁止直接指向旧 BGE-M3 集合。

~~~dotenv
GATEWAY_MODE=live
VISION_MODEL=deepseek-flash
MODEL_ROUTING_ENABLED=false
OLLAMA_CHAT_MODEL=
EMBEDDING_MODE=ollama
OLLAMA_EMBEDDING_MODEL=qwen3-embedding:0.6b
EMBEDDING_MODEL=
OLLAMA_EMBEDDING_BASE_URL=http://127.0.0.1:11434
OLLAMA_EMBEDDING_REQUIRE_GPU=false
OLLAMA_REQUIRE_GPU=false
RETRIEVAL_LOCAL_EVIDENCE=false
MILVUS_COLLECTION=eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1
MILVUS_ANSWER_CACHE_COLLECTION=eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1_answers
MINERU_API_URL=http://127.0.0.1:18600
MINERU_BASIC_ENABLED=true
~~~

~~~bash
docker compose -p suwen-ai-app -f compose.app.yml up -d --no-build api worker web
curl -fsS http://127.0.0.1:13000/api/health/ready
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:13000:127.0.0.1:13000 deploy@server
~~~

打开浏览器访问 `http://127.0.0.1:13000`。前端代理同源的 API 请求，应用端口通过 SSH 转发访问。

## 模型模式

| `GATEWAY_MODE` | 本地用途 |
|---|---|
| `stub` | 默认；确定性开发桩，不需要模型密钥 |
| `live` | 联调真实模型，密钥只写未提交的 `.env` |
| `record` | 临时录制调试，输出必须放仓库外 |
| `replay` | 回放已有磁带 |

stub 输出不能用来判断模型质量。真实模型、嵌入、重排和联网搜索变量见 `.env.example`。

默认的 cheap、standard、strong 和 plan 档位使用官方 `deepseek-flash`。`DEEPSEEK_API_KEY` 填充使用官方
地址且留空凭据的档位，已配置的 `*_API_KEY` 优先。图片通过 `VISION_MODEL` 使用 standard 档的接口和凭据。
`*_ENABLE_THINKING=false` 让网关向 DeepSeek 发送 `thinking: {type: disabled}`。
Token 单价用于项目预算估算，实际费用以供应商账单为准。[DeepSeek 模型与计费](https://api-docs.deepseek.com/quick_start/pricing/)

## 教材检索与 Ollama

当前正式部署方案统一采用 **Ollama `qwen3-embedding:0.6b`（1024 维）+ Milvus 原生 BM25 + MinerU 4.4.6 ONNX Basic CPU 分层解析 + 远端 `deepseek-flash` 生成**，不在服务器部署本地 Ollama Chat 模型（详见上节 [Linux 服务器部署](#linux-服务器部署) 与下方的 [独立 Embedding 服务](#独立-embedding-服务)）。当前方案在 `cpu1`（4 vCPU ARM64，无 GPU）上的完整五维实测、两次资料扩容配对评测、失败样本及局限性已汇总于 [README 真实评测章节](../README.md#真实评测与实验记录) 与 [MinerU + Qwen3 升级实测报告](final-audit/mineru-qwen3-upgrade-20261215.md)。

### 历史实验：本地 Ollama 生成、引文选择与 BGE-M3 基线

> **版本边界说明**：本小节及下方的合成语料消融记录的是 **2026-12-15 切换至 `qwen3-embedding:0.6b` 与删除服务器本地 Chat 模型之前的历史实验**（在 RTX 5060 Laptop GPU 开发机上使用 `bge-m3` 与 `qwen3:4b-instruct-2507-q4_K_M`）。保留这些配置与数据仅用于追溯历史实验设计与离线复现，**不代表当前线上部署配置**。

以下历史配置曾在本地 GPU 环境用于比较 Ollama 本地生成和本地引文选择（运行 `ollama pull bge-m3` 与
`ollama pull qwen3:4b-instruct-2507-q4_K_M`）：

~~~dotenv
EMBEDDING_MODE=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434
GATEWAY_MODE=live
OLLAMA_CHAT_MODEL=qwen3:4b-instruct-2507-q4_K_M
OLLAMA_REQUIRE_GPU=true
MEMORY_SEMANTIC_MODE=auto
RETRIEVAL_ENABLE_RERANK=false
RETRIEVAL_CANDIDATE_K=64
RETRIEVAL_LOCAL_EVIDENCE=true
WORKER_MAX_JOBS=1
~~~

教材和语义记忆使用同一 BGE-M3 Embedding 服务。客户端按四条一批串行请求 1024 维向量。
开启 `OLLAMA_REQUIRE_GPU=true` 时，API 和 Worker 在启动阶段核对要求 GPU 的模型的 `size_vram` 和 `size`。无法完全驻留 GPU 时启动失败。
可在服务日志查 `ollama_gpu_verified`，或在运行时访问 `/api/ps`。单模型调度时两种模型轮流占用显存。
设置 `OLLAMA_CHAT_MODEL` 后，文本生成和来源核验均使用本地模型。
需要识别图片和扫描 PDF 时，可保留 Ollama 文本配置，同时设置 `VISION_MODEL=deepseek-flash`、
`STANDARD_BASE_URL=https://api.deepseek.com`、`STANDARD_API_KEY` 和 `STANDARD_ENABLE_THINKING=false`。
视觉请求使用 `STANDARD_*` 的接口、凭据和 token 单价。详见 [DeepSeek 图像输入](https://api-docs.deepseek.com/guides/vision/)。
在上述配置下，向量和关键词检索分别取 64 个候选。当两路首选属于不同小节时，本地模型分批阅读融合结果中的前 32 段，
选出能直接回答问题的原句。服务端在候选正文中核对引文，保留混合检索的首条并最多提升两个有直接依据的片段。
同一小节的双路首选走原有排序。模型不可用或引文无法核实时仍返回混合检索结果。引文选择不会开启问答的高置信度快路径。
启用该配置时，课程问答首先检索用户原问题。若已找到直接作答的原句，答题 Agent 可选择原句并附上片段引用；
服务端核对正文后原样展示。原句不足时，继续按课程资料作答或说明依据不足。
模型用法见 [Ollama embed](https://docs.ollama.com/api/embed) 和
[运行中模型的显存字段](https://docs.ollama.com/api/ps)。

### 独立 Embedding 服务

可以将 `compose.embedding.yml` 放到单独的 CPU 服务器。镜像支持 Linux ARM64 和 AMD64，模型文件保存在持久化卷。

~~~bash
docker compose -p suwen-ai-embedding -f compose.embedding.yml up -d --wait
docker compose -p suwen-ai-embedding -f compose.embedding.yml exec ollama ollama pull qwen3-embedding:0.6b
~~~

独立 PDF 结构化解析服务（`MinerU 4.x` ONNX Basic，纯 CPU 无 GPU 依赖）使用 `compose.mineru.yml` 启动：

~~~bash
docker compose -p suwen-ai-mineru -f compose.mineru.yml up -d --build
~~~

Ollama 默认绑定服务器回环地址 `127.0.0.1:11434`，MinerU 默认绑定 `127.0.0.1:18600`。
当 API 和 Worker 运行在 SSH 客户端所在主机时，需要分别转发这两个端口。以下示例假设两项服务部署在同一台服务器；分开部署时，分别连接对应服务器建立隧道。

~~~bash
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:11435:127.0.0.1:11434 \
  -L 127.0.0.1:18600:127.0.0.1:18600 deploy@server
~~~

~~~dotenv
EMBEDDING_MODE=ollama
OLLAMA_EMBEDDING_MODEL=qwen3-embedding:0.6b
OLLAMA_EMBEDDING_BASE_URL=http://127.0.0.1:11435
OLLAMA_EMBEDDING_REQUIRE_GPU=false
MINERU_API_URL=http://127.0.0.1:18600
MINERU_BASIC_ENABLED=true
~~~

API 和 Worker 与服务部署在同一台服务器时，无需 SSH 转发，Embedding 地址直接使用 `http://127.0.0.1:11434`，MinerU 地址使用 `http://127.0.0.1:18600`。

API 和 Worker 在同一个环境中用以上配置连接 Embedding 与独立 MinerU Basic 解析服务（`127.0.0.1:18600`，聊天附件也在独立子进程解析，不在 FastAPI 请求线程内直接解析文档）。聊天和来源选择由 `OLLAMA_BASE_URL`
及各模型档位控制。省略 Embedding 专用设置时，客户端使用原 Ollama 地址并继承 GPU 策略。
迁移到其他主机时核对 `/api/tags` 中的模型摘要和输出维度。切换模型权重时必须使用 `scripts/reencode_milvus_embeddings.py` 为新向量空间重建版本化索引，禁止混用不同模型的向量集合。

以下《动手学深度学习》导入与评测记录、以及 `v2.jsonl` 三本合成教材（60 题，54 道可答题）消融表同样属于**历史 `BGE-M3` / 本地 GPU 阶段基线**（当前 `qwen3-embedding:0.6b` 在服务器上的同语料配对结果与扩容复测见 [MinerU + Qwen3 升级实测报告](final-audit/mineru-qwen3-upgrade-20261215.md)）：

启动服务并准备演示账号后，可将《动手学深度学习》中文教材导入新知识库，再运行课程评测。

~~~bash
python scripts/import_d2l_course.py --demo
python -m eval.run_course_rag --demo --output /tmp/eduagents-deep-learning-course.json
~~~

导入器按固定版本的官方目录获取 140 份 Markdown 和一份书目文件，合并为 20 份课程资料。代码、公式和原文链接随章节保存。
默认收据位于 `~/.local/share/eduagents/course-imports/d2l-zh/import.json`，重跑使用同一收据续传。使用其他账号时提供环境变量
`EDUAGENTS_TOKEN`，每个课程可用单独的 `--work-dir` 并在评测端传 `--receipt`。题集覆盖 15 个教学章节和 3 个资料外问题；
其中 6 道课程题和 3 道资料外题串行经过实际聊天接口。评测分别记录指定小节排名、答案事实检查、引用打开结果、拒答原因和缓存命中。
原文与许可证见 [D2L 中文教材仓库](https://github.com/d2l-ai/d2l-zh/tree/e6b18ccea71451a55fcd861d7b96fddf2587b09a)。

该评测的教材索引包含 1585 个父块和 3374 个可检索子块，逐个核对了 PostgreSQL 与 Qdrant 的子块 ID 和租户。
原 20 候选、关闭重排的基线中，15 道章节题有 14 道的指定小节排在第一，GPU 异步计时题未进入前三。8 道聊天均未使用答案缓存，5 道课内题
通过内容检查并引用了可打开的指定章节，3 道资料外题在检索后以 `insufficient_evidence` 拒答。
首次测量发现关键词检查漏掉交并比解释中的错误，复测增加了矛盾表述检查。这组结果用于回归，样本数量不足以估计整门课的教学正确率。
该次串行评测耗时 272 秒。RTX 5060 Laptop 的整卡显存采样峰值为 3839 MiB，
WSL 的 7797 MiB 内存中最低有 3496 MiB 可用。API、Worker、评测及其子进程合计 PSS 的采样峰值为 1154 MiB。

启用本地引文选择后，通过同一课程的 HTTP 检索接口重跑 15 道有标注题，指定小节 15/15 进入前三，
其中 14/15 仍排第一。GPU 计时原题排第三，另外两种问法中直接解释异步执行的原文分别排第一和第二。
三次均使用返回的片段 ID 成功打开了原文。另用 Qwen3 4B 通过 Ollama GPU 推理把原题连续问了两次。
两次回答都解释了前端返回时后端可能仍在执行，并说明了同步计时的方法。按回答正文的编号打开引用，
两次均定位到「计算性能 > 异步计算 > 通过后端异步处理」。平方误差对照题给出了单样本损失公式，
三道课程未收录的问题均拒答且引用数为零。这组问答使用内存任务存储。

已有 Qdrant 教材切换 Embedding 时先停写入索引的 API 和 Worker，保留原配置，执行
`EMBEDDING_MODE=ollama python -m scripts.legacy.reembed_ollama`（仅显式授权的离线维护环境）。
脚本分页重建独立集合，并复核新旧所有片段的 ID 与内容散列。核对成功后切换配置、重启服务。
原集合保留迁移时的内容，后续新增资料需在回切时重新索引。

以下两次运行分别重建独立临时索引。评测先检查教材文件名，再匹配标注片段或章节。
稠密向量取自 BGE-M3。历史 Qdrant 使用本地 TF/长度近似；当前 Milvus 使用原生 BM25，排序使用 RRF 融合。
模型和融合方法见 [M3-Embedding](https://arxiv.org/abs/2402.03216) 和
[Qdrant Hybrid Queries](https://qdrant.tech/documentation/concepts/hybrid-queries/)。

~~~bash
EMBEDDING_MODE=ollama python eval/run_retrieval_eval.py --vector-backend milvus --golden eval/golden_set/v2.jsonl --corpus-dir corpus --no-rerank --no-sparse --output /tmp/eduagents-dense.md
EMBEDDING_MODE=ollama python eval/run_retrieval_eval.py --vector-backend milvus --golden eval/golden_set/v2.jsonl --corpus-dir corpus --no-rerank --output /tmp/eduagents-hybrid.md
~~~

用 `--vector-backend milvus` 可在配置的 Milvus 服务上复跑。指定 `--corpus-dir` 时会创建独立临时集合并在结束后清理。

这组实验使用 RTX 5060 Laptop。三本合成教材共 60 题，其中 54 题有答案。

| 检索方式 | 正确来源排第 1 | 正确来源进前 3 | MRR |
|---|---:|---:|---:|
| BGE-M3 | 41/54 | 51/54 | 0.8500 |
| BGE-M3 + 关键词 | 48/54 | 53/54 | 0.9290 |

剩余 6 题缺少教材依据。关闭精排时不给融合分数套用精排器的拒答阈值。引用是否支持回答
由问答 Agent 单独核验。区分召回质量与答案依据的方法可参见 [Ragas](https://arxiv.org/abs/2309.15217)。
两轮预热条件不同，本表只比较检索质量。

在临时索引上可直接运行真实教材问答。例如，给上述混合检索命令添加
`--qa-ollama-model qwen3:4b-instruct-2507-q4_K_M --qa-case-id q01 --qa-case-id q55`，
即可分别检查一道可答题与一道缺资料题。省略题号会覆盖整套题。模型从问答工具读取检索结果，
报告记录是否拒答、是否引用标注来源、有没有交付成功。核验服务失败单独记为失败。

### 证据管理与独立 qrels 回归（2026-12-13）

章节级 Hit@K/MRR 继续用于历史回归，不能解释为完整 Chunk Recall@K。独立 qrels 文件
用 `relevance{chunk_id:grade}` 保存人工判断，`complete` 明确是否覆盖整个测试语料；
标注不会传给生成模型。Recall 的分母包含所有已标注正例，包括未召回 Chunk；标准 nDCG
使用 `2**grade - 1` 增益及所有已标注正例的理想排序。重复 ID 只能获得一次增益，未返回的
标注问题计零。教材局部标注只报告相对已标注集合的分数。

[dl12 原文标注](../eval/golden_set/deep-learning-qrels.jsonl)核对固定教材 revision、原文
引句和 Chunk 正文散列，共 16 个判断、11 个正例，尚非全教材完整标注。
[本次实际检索结果](../eval/results/agentic-rag-dl12-qrels.json)沿用 3374 子块、BGE-M3、
candidate K=64、final K=8、RRF k=60，关闭精排和本地引文选择。四路共享一次真实查询
Embedding，复用已有文档向量，文档 Embedding 调用为零；各路径预热一次。
Milvus 为本机 3.0.7，Embedding 通过现有 SSH 转发访问服务器 BGE-M3。

| 路径 | 已标注 Recall@64（候选） | 已标注 nDCG@64（候选） | 最终 Recall@8 / nDCG@8 |
|---|---:|---:|---:|
| 旧 TF/IP 稀疏 | 2/11 | 0.11833 | 0 / 0 |
| 原生 BM25 | 2/11 | 0.11623 | 0 / 0 |
| Dense | 3/11 | 0.16340 | 0 / 0 |
| Dense + 原生 BM25 + RRF | 3/11 | 0.19041 | 0 / 0 |

原生 BM25 排第 6 的章节匹配 `ee58ef23-982b-4f07-b717-2f438e3cedff` 是让读者作答的
练习，标为 0，无法支持 GPU 异步计时题。真实机制原文在候选中仍排名偏后，最终截断全部
漏检。不能据此宣称检索或答案质量提高。该次只运行检索，没有生成最终回答或验证实际拒答，
也未重跑顺序/并发延迟实验；首次 SSH 转发中断产生的 HTTP 502 已记录，重连后成功复跑。

以下命令使用此前保留的隔离评测 Collection，不读写业务 Collection：

~~~bash
export LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib
PYTHON=/home/shunw/miniforge3/envs/eduagents/bin/python
$PYTHON -m eval.compare_bm25_retrieval \
  --receipt /home/shunw/.local/share/eduagents/course-imports/d2l-zh/import.json \
  --collection suwen_eval_bm25_20261213 --legacy-collection suwen_eval_ip_20261213 \
  --uri http://127.0.0.1:19530 --embedding-uri http://127.0.0.1:11435 \
  --qrels eval/golden_set/deep-learning-qrels.jsonl --case-id dl12 --skip-latency \
  --output /tmp/suwen-evidence/dl12-qrels.json
$PYTHON -m eval.run_evidence_regression --uri http://127.0.0.1:19530 \
  --output /tmp/suwen-evidence/controlled.json
~~~

[受控语料](../eval/golden_set/evidence-regression-corpus.jsonl)只有三个文档，
[独立 qrels](../eval/golden_set/evidence-regression-qrels.jsonl)覆盖全部文档，其中两个
正例。[真实 Milvus 回归结果](../eval/results/agentic-rag-evidence-regression.json)验证
活动容量为 1 时新资料能进入、旧资料仍可读取并引用；返回一个正例时 Recall@2=0.5，
nDCG@2=0.613147。运行耗时 88 ms，核验调用 1 次、费用 0。Dense Embedding 和答案核验
使用确定性 Stub，该结果只证明宿主证据管理及指标正确性，不证明真实模型答案质量。

原有检索评测入口可加 `--qrels <独立标注.jsonl> --json-output <结果.json>`，保存 Dense、
Sparse、RRF、精排、最终候选及错误；加 `--qa-ollama-model` 才记录实际回答、引用、拒答、
模型调用次数、延迟和费用。检索层拒答代理单独展示；端到端正常拒答的分母排除并单列
检索/核验服务失败和未完成任务。

本次执行的回归命令与结果（模型为 Stub，PG/Redis 为一次性隔离资源）：

~~~bash
$PYTHON -m pytest tests/unit -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  $PYTHON -m pytest tests/integration -q
$PYTHON -m pytest tests/unit/test_evidence_management.py tests/unit/test_qrels_eval.py \
  tests/unit/test_eval_metrics.py tests/unit/test_qa_tools.py -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  $PYTHON -m pytest tests/integration/test_evidence_registry.py tests/integration/test_org_kb.py \
  tests/integration/test_rag_e2e.py tests/integration/test_research_chat.py -q
$PYTHON -m ruff check packages apps tests alembic eval scripts
$PYTHON -m compileall -q packages apps tests alembic eval scripts
$PYTHON scripts/check_docs.py
git diff --check
~~~

全量单测 1042 passed（190.21 s）；全量集成 255 passed、22 skipped（183.92 s）。
随后新增取消/恢复、可选 QA 失败和评测空结果区分等定向回归，63 passed（2.02 s）。
集成首次运行发现重复 citation 事件，修正后全量集成通过。最终补跑真实 PG 授权撤销和
Milvus 问答/机构库/网页引用回归，10 passed（32.75 s）；Ruff、编译、文档链接和 diff
检查通过。跳过项的条件保留在测试声明中，不作为通过项目。

本次未修改服务部署或业务数据；只读确认服务器 Milvus 3.0.7 的业务 Collection
`eduagents_chunks_ollama_bge_m3_v1` 仍为 16 条。新增代码需要按正常发布流程部署后才会
影响线上任务，回滚代码可回到本次修改前提交 `fbed58cded1edff79c3bfc11bd43dfa15a33e1ae`；
任务新增状态字段无需 Schema 迁移，旧程序仍消费活动 `evidences`。

## Harness 运行与旧会话迁移

教育任务由原生 DSH 运行，领域工具定义教学规则；单次评分/评审服务仍可直接使用网关。
`HARNESS_TIMEOUT_SECONDS` 默认 180 秒，`HARNESS_MAX_CONCURRENCY` 默认 8，
`HARNESS_MAX_MODEL_CALLS` 默认 24，`HARNESS_CONTEXT_WINDOW_TOKENS` 随默认的 DeepSeek Flash 设为 1000000。
切换模型时同时配置 `GATEWAY_MODEL_CAPABILITIES` 的真实窗口与输出能力，包括 BYOK 和回退路由；
默认输出硬上限 `GATEWAY_DEFAULT_MAX_OUTPUT_TOKENS=393216`，常规缺省输出预算为 65536，
DeepSeek 非思考请求缺省为 8192。网关估算输入、工具 schema、推理和图片占位，再校验输入加输出；
这不是精确 tokenizer 或未知模型能力探测。
摘要预算默认由窗口/16 起步，实际压缩取此值与 `max(512, 历史估算tokens/4)` 的较小值，
再受模型上限约束。
`HARNESS_COMPACTION_MAX_TOKENS` 可显式覆盖摘要预算；headroom 默认至多65536并加上宿主上下文
估算，近期历史保留比默认0.2。摘要没有固定从2048 tokens起步的策略。
Harness 原生会话档案上限为 `HARNESS_ARCHIVE_MAX_BYTES=104857600`（100 MiB 解码文件字节），
独立于 token 窗口；base64 与 JSON 额外占用数据库空间。
示例配置将根会话并发设为 2、全局子 Agent 并发设为 1、Worker 并发作业数设为 2。
自动压缩请求也计入模型调用上限。超时和取消回收子进程并保存可用原生检查点。
SDK 处于预览阶段，升级时同时验证 profile patch、原生日志、压缩及工具协议。

原生桥只使用 SDK `0.2.2rc2` 公开工具 schema、`exec.callId` 和 Session/resume/close 接口。
初始化/关闭分别有30/10秒默认期限，宿主保留线程所有权并完成回收；OS级永久阻塞线程不能强制
终止。Python SDK 没有接入可注入的外部或增量 Session store，检查点仍整份保存原生归档。

新计划默认使用 `PLAN_GENERATION_MODE=guided`。Harness 根据授权资料和学习证据提交教学活动，
服务端分配时长、安排依赖并等待学生确认。选择 `PLAN_GENERATION_MODE=team` 可运行独立的研究、规划和审查会话，
需同时设置 `EDUCATION_PROMPT_VERSION=edu-v2` 和 `AGENT_COLLABORATION_ENABLED=true`。
`single` 可用于复现旧单会话方案，已开始的任务从原会话恢复。
默认最多 8 个子 Agent、全局 3 个并发子任务、96 次共享逻辑调用、3 元估算费用和 2 次规划
返工。父子 Agent 的实际循环均由 DSH 执行；`edu-v1` 和已准入的单会话任务继续按原架构恢复。
协调任务的整体超时默认 360 秒（`AGENT_COLLABORATION_TIMEOUT_SECONDS`），单个子会话仍
使用 Harness 的 180 秒限制，避免多个角色串联时过早终止。
配置详见 `.env.example`。本地语义记忆可执行 `make install-memory` 后设置
`MEMORY_SEMANTIC_MODE=local`，首次启动下载中文模型到 `MEMORY_MODEL_CACHE_DIR`；嵌入
不可用时保持词法召回。auto 使用已配置 live 嵌入，disabled 关闭语义计算。

~~~bash
make migrate
~~~

`make migrate` 只应用 Alembic，包括 `0040` 原生任务、`0041` 记忆和 `0042` 协作者迁移。已有旧 LangGraph checkpoint
且需要恢复其待确认业务状态时，停 API/Worker 后显式执行离线导入：

~~~bash
python -m pip install -e 'packages/core[legacy-migration]'
make migrate-legacy
~~~

新库无需旧依赖。导入器不执行旧图、不删除旧表、不覆盖新会话。`test_dsh_runtime.py`
和 `test_native_agent_tasks.py` 使用真实配套二进制，验证工具执行、确认权限、原生恢复、
压缩、取消、BYOK 与计量。测试替身生成的内容明确标记为开发桩，不能用于模型质量结论。

### 进程资源与供应商账户配额

[runtime_resources](../packages/core/src/eduagents_core/runtime_resources.py)提供有界准入和最多1024条
耗时样本。默认 Harness 活动/等待为8/32、排队30秒；模型为16/64、请求总期限180秒；
检索等待上限32，检索准入等待使用检索期限。`.env.example` 将本地 Harness/Worker 活动数压到2。
多个进程各自拥有这些上限；同任务PG锁、连接池、检索RPC和子Agent并发仍是独立限制。

`PROVIDER_RATE_LIMITS` 是按模型名或 base URL host 配置的 JSON，如
`{"deepseek-flash":{"group":"deepseek-account","rpm":60,"tpm":1000000,"concurrency":2,"token_mode":"input_output"}}`；
数字只是格式示例，部署必须填写真实供应商账户额度。模型规则优先于host，`group`显式让多个
模型/端点共享同一桶；桶标识由group和凭据哈希组成，不持久化文本或Key。TPM可选择仅input，
否则包含输出预留；请求本身超过TPM预留会拒绝。Redis使用自身时间原子领取一分钟配额和并发lease，
实际usage校正估算，取消/异常结束释放lease，缺usage保留估算。API/Worker启动均初始化此协调器。
Ollama Embedding 与远端 Embedding/Rerank 都经过同一尝试边界，模型规则须使用实际模型名
（默认本地为 `qwen3-embedding:0.6b`）。响应JSON解析失败或冷却通知失败也执行结算；冷却失败记录错误，
保留供应商原错误。结算独立任务最多5秒，首个取消等待有限清理后传播，二次取消可立即返回，
清理任务仍在自身期限内结束；进程崩溃或Redis不可用时最终依赖lease过期。
流式请求使用一个绝对截止时间，每次读取增量在当前Task中绑定期限，避免代际检查切换Task后
丢失总超时；heartbeat同时续期active桶的键TTL。

`PROVIDER_RETRY_AFTER_COORDINATION=true` 默认共享供应商冷却，即使未配置RPM/TPM。
强制配额存储不可用时拒绝调用，只协调冷却时可降级；这不等于共享限额已生效。
聊天网关负责最多 `GATEWAY_MAX_RETRIES=3` 次尝试，Embedding/Rerank helper最多重试3次（含首次共4次）；
HTTP SDK和DSH额外重试关闭，重试等待取
Retry-After与指数退避较大者并加抖动；超过请求期限的Retry-After直接返回可重试错误。
每次HTTP尝试均重新经过配额，成功流建立后的失败不自动重放。Harness逻辑调用预算不替代
真实HTTP尝试/费用记录。管理员可通过 `/api/admin/runtime-metrics` 观察当前API进程，部署监控需另行汇总。

聊天SSE缓存默认128事件/1048576字符，慢订阅溢出结束订阅并继续后台保存。
教育任务缓存默认128事件/4194304字节，溢出停止进度但等待任务检查点/终态；物理取消仍取消任务。
恢复读取PG状态或聊天历史，不能从内存事件缓存重放。最终聊天答案仍保存在独立累积器和业务历史中。

### 0046/0047 升级、恢复与回滚（历史节点；当前 head 为 0052）

> 注：当前仓库与服务器最新 Alembic 单一 head 已推进至 `0052`（`0048`–`0052` 完整升级、废弃空表清理及业务回滚边界见 [迁移与回滚说明](final-audit/migration-and-rollback.md)）。本节保留 `0045 → 0046 → 0047` 计划与文档发布代际机制的专项恢复与回滚步骤。

当时迁移链为 `0045 → 0046 → 0047`，须暂停所有新旧API、ARQ与维护写入，保留符合现有
数据保留政策的数据库备份，核对当前chunk集合配置，再用高权限迁移DSN执行：

~~~bash
make migration-check
python -m alembic upgrade head
~~~

[0046](../alembic/versions/0046_plan_publication_intents.py)建Plan确认Head/Intent及RLS，历史正式
Plan回填published墓碑，旧completed检查点回填needs_confirmation而不猜确认顺序。
上线后核对正式Plan仍可读、旧未发布检查点要求显式approved确认、pending补偿任务有界。
`PLAN_PUBLICATION_BATCH_SIZE/PLAN_PUBLICATION_MAX_ATTEMPTS` 默认20/5；分钟级扫描仅恢复已确认载荷，5分钟claim
lease和随机token防止旧Worker写回，业务错误停止自动补偿，瞬时错误退避。PG保存确认事实，
Redis只调度，不要求模型再生成；新确认使较早pending失效，删除正式计划保留墓碑。

[0047](../alembic/versions/0047_document_publication.py)回填发布/分块代际、历史发布状态和中间态
摄取意图，将历史未发布子块ID按最多128个写清理outbox；不调用模型或Embedding。
历史ready/partial_ready/enriched/enriching按既有语义保留发布，迁移本身不能证明索引完整，
须核对vector-reconcile、发布分块预览和检索。新构建保留旧发布，完整索引后才事务切换。
`INGEST_RECOVERY_BATCH_SIZE/INGEST_CLAIM_TIMEOUT_SECONDS` 默认100/1800，分钟级PG扫描恢复
投递和claim，原件大小/哈希失败及三次执行恢复耗尽明确失败。Redis丢队列不会丢PG意图，
对象存储与PG仍不是分布式事务。[具体恢复链](../apps/worker/src/eduagents_worker/document_recovery.py)。

回滚0047时保持全部写入冻结，使用当前代码和指向当前Milvus chunk集合的配置执行：

~~~bash
python scripts/rollback_document_publication.py --writers-frozen
python -m alembic downgrade 0046
~~~

清理器完整扫描点元数据后才删除未发布/无PG发布来源的点，保留发布点，递增KB缓存版本并完成
适用集合的vector_build/doc_generation任务；不调用模型/Embedding，不改独立答案缓存集合。
它仅支持当前配置Milvus chunk集合，扫描页上限或不完整会失败；完整元数据驻内存，资源随集合
规模增长。其他后端/集合的未完成清理必须先按对应配置处理，不能伪造done。
0047 downgrade有未完成vector_build/doc_generation就拒绝；成功后只保留已发布分块，恢复
Document.version/status并删除发布字段。再恢复0046对应代码/配置，核对索引与读取后启写。
无已发布版本的文档不会变成成功资料，需要重新摄取。

若继续回滚0046，仍先停新API/Worker，再执行 `python -m alembic downgrade 0045` 并恢复
0045对应代码；正式Plan保留，待发布意图/确认Head被删除，旧代码失去延迟发布顺序栅栏和自动
恢复能力。有未完成确认应先处理或在恢复后要求用户重新确认。更早Memory迁移的回滚见下文
历史记录，必须先按逆序处理0047/0046，不能直接绕过文档清理降级。

### 本批受控基线与限制（2026-12-14）

以下是已保存的专项/采样JSON记录，不代表本批当前代码的全量检查结果；全量结论以实际运行日志为准。

| 记录 | 条件与结果 | 可得结论 |
|---|---|---|
| [文档一致性](../eval/results/document-consistency-20261214.json) | 隔离真实PG/Redis/Milvus，固定查询向量、并发1、各一条正确性样本；旧删除结果2条，当前0条且保留2条合法结果；12.01→86.48 ms | PG核验与4/8/16有限扩召正确，耗时上升；样本不足以估计P50/P95或生产性能 |
| [Harness边界](../eval/results/harness-boundaries-and-resources-20261213.json) | 真实SDK0.2.2rc2、控制模型、无真实LLM，并发1、预热1次/测量5次；启动P95 398.54→416.14 ms；正常checkpoint仍3次，原始字节11734→11782 | 工具权限与错误保持得到验证，启动P95未改善，未测得正常checkpoint写入减少；sink是内存回调，无真实PG写入 |
| [资源准入](../eval/results/resource-admission-20261214.json) | 活动4/等待4、控制5ms任务、无PG/SDK；32请求突发从全接收/等待峰28变为接收8/拒绝24/等待峰4；未消费6000事件由6000保留变1条控制错误 | 验证控制组件的有界拒绝与缓冲；成功请求延迟排除了拒绝请求，不能声称真实模型或生产容量提升 |

复现入口为 [文档一致性测试](../tests/integration/test_document_consistency.py)、
[0047迁移测试](../tests/integration/test_migration_document_publication.py)、
[SDK采样器](../eval/capture_harness_resource_baseline.py)和[准入采样器](../eval/capture_resource_baseline.py)。
这些基线共用WSL主机且其他任务可能并行；文档旧样本未在最终记录中重跑，生产并发、真实模型
费用、长期稳定性和跨进程总容量仍需独立测量。当前归档仍整份持久化，满窗口和大集合内存边界
不能由这些小样本推出。有限来源补查可能不足以填满候选，PG快照后发生的删除仍需后续读/提交再核验。

本批最终源码验收及真实调用链、源码位置、故障复现、架构差异、迁移状态和剩余边界见
[批量交付记录](../eval/results/suwen-batch-reliability-20261214.json)。全部实现收口后运行：

| 检查 | 结果 |
|---|---|
| 完整后端单元测试 | 1128 passed，214.24秒 |
| 完整后端集成测试 | 340 passed、25 skipped，316.76秒；真实隔离PG/Redis、原生Milvus与Harness SDK |
| 模型/配额/Embedding专项 | 36 passed，8.62秒；受控HTTP响应与真实Redis |
| 新0047迁移与回滚专项 | 1 passed，14.80秒；真实PG/Milvus，保留发布点及语义答案缓存 |
| Plan前端 | 9 passed，1.15秒；定向ESLint与完整TypeScript检查通过 |
| 静态检查 | Ruff、compileall、5份维护文档链接、diff检查通过，Alembic唯一head为0047 |

25项跳过包括24项需显式启用的迁移检查和1项Memory性能检查，不计为通过。
0046迁移回归包含在完整集成套件；0047迁移另行显式运行。测试仍有既有依赖弃用/兼容性warning。
原始日志路径和前几轮失败原因保留在交付JSON中；模型内容和成本为受控数据，不能作为真实LLM质量或费用结果。

本机实际验收命令（激活项目环境，必要时设置该环境的 `LD_LIBRARY_PATH`）：

~~~bash
EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/unit -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest tests/integration -q -rs
INTEGRATION=1 MIGRATION_TESTS=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 python -m pytest -q tests/integration/test_migration_document_publication.py
~~~

Web命令在 `apps/web` 执行：

~~~bash
npm run test:unit -- app/plans/page.test.tsx
npx eslint app/plans/page.tsx components/plans/plan-parts.tsx app/plans/page.test.tsx
npx tsc --noEmit
~~~

本次没有生产迁移或部署；若要上线，先按上节冻结写入、迁移、核验，再切换代码。
原文引用与重建版本、source保存和claim续约的最后审查修复通过最终全套回归，性能样本未因此重采样。

## 验证命令

GitHub Actions 在 `course-learning` 的推送和指向 `main`、`course-learning` 的 PR 上运行静态检查、
单测、隔离集成测试、迁移回归、真实 Milvus 的索引回归及 Web 构建。模型回归使用确定性替身；
需要模型密钥、GPU 或人工判断的评测按本节命令单独运行。Web 测试默认使用一个进程，
可通过 `WEB_TEST_WORKERS` 调整。

后端静态检查与单测：

~~~bash
make docs-check
make lint
make compile
make test-unit
~~~

提示词版本和离线进化：

~~~bash
make eval-prompts-smoke
# 显式调用已配置的真实模型；候选与报告保存在临时目录。
python eval/run_prompt_evolution.py \
  --live --propose-version edu-v3-candidate --candidate-output /tmp/edu-v3-candidate.json \
  --repetitions 2 --max-calls 600 --max-cost-cny 10 \
  --output /tmp/eduagents-prompt-comparison.json
~~~

`--live` 的费用上限覆盖主 Agent、压缩、独立评审和候选反思；达到上限后停止新调用，
最后一个在途调用仍按实际费用计入。CLI 在固定合成资料上比较教学策略，不访问应用数据库。
已有候选可用 `--candidate /tmp/edu-v3-candidate.json` 代替 `--propose-version` 和 `--candidate-output`。
edu-v2 的进化候选必须保留四个协作角色策略；固定权限与程序检查不由模型修改。

架构对照借鉴协调者与工作 Agent、独立评审的设计，用同一组输入分别跑直接生成、单 Harness
和协作 Harness。默认选留出案例，可用 `--case-id` 指定案例。[Building effective agents](https://www.anthropic.com/engineering/building-effective-agents)

~~~bash
make eval-agents-smoke
python eval/run_agent_ablation.py \
  --live --case-id plan-holdout-prerequisite --case-id plan-holdout-observable \
  --repetitions 2 --max-calls 600 --max-cost-cny 10 \
  --output /tmp/eduagents-agent-ablation.json
~~~

直接生成不具有工具确认/恢复能力；比较的质量来自同一评审对实际成果的匿名评分。
报告另列契约检查、失败、调用和墙钟耗时。所有真实调用包括评审都消耗预算，报告不会写
入学习历史；开发桩仅覆盖协议，不能用于宣称协作质量提升。

比较架构时先核对报告的 `case_ids`、`expected_runs`、`recorded_runs` 和 `status`。
例如两题、三种架构、各跑一次应该有六条记录。只有完整运行才适合比较总成本。
`clean` 要求实际架构与指定配置一致、真实生成完成、程序契约通过，且匿名裁判至少 3/4 分、没有违规。每份合格成果的
`generation_calls_per_clean` 和 `generation_wall_ms_per_clean` 将该架构所有已记录尝试
的生成开销除以合格数，包含失败尝试，单列评审开销；合格数为零时这两个值为 `null`。

Ollama 生成模型共用同一评测入口。以下命令预热模型后，串行跑直接生成、单 Harness 和协作
Harness。12 个计划约束案例各自声明了天数、可用时间、教材和验收标准，可按 ID 选择。
报告分别记录生成和评审的调用次数、费用与耗时。费用字段仅统计云供应商调用。

~~~bash
ollama pull qwen3:4b-instruct-2507-q4_K_M
python eval/run_agent_ablation.py \
  --ollama-model qwen3:4b-instruct-2507-q4_K_M --golden eval/golden_set/plan-constraints.jsonl \
  --case-id plan-simple-units --case-id plan-complex-short --repetitions 1 --max-calls 250 \
  --output /tmp/eduagents-plan-gpu.json
~~~

在调整本地团队交接前，RTX 5060 Laptop 上用 `qwen3:4b-instruct-2507-q4_K_M` 对
`plan-simple-units` 和 `plan-complex-transfer` 各跑一轮，直接生成和单 Agent
都交付了 2/2 份草案，三角色协作交付了 0/2 份。三种架构均有 0/2 份通过全部质量检查。
当时的协作实现未能在这两个用例上交付合格草案。

本地 `team` 通过独立 Harness 会话完成研究、规划和教学审查。协调工具从实际返回值传递任务 ID，
规划员基于研究资料写活动，服务端编排日期、时长和步骤依赖。独立审查会话按草案重算先修顺序、起点、每日预算与复习依赖，
再由审查模型核对原文对活动的支持程度，以及教学与练习能否实现目标；六项结果和依据均随审查交付。
退回的稿件与审查意见一起交给下一位规划员，改稿需要重新审查。审查通过后等待用户确认，用户编辑的版本也需要独立复审。

使用同一 Qwen 4B、8192 token 上下文，将三天几何、速度换算、二分查找验证表三个用例各运行两次，
六次均通过确认流程和五项计划约束，三次在独立审查退回后修改并通过。六次的同模型匿名质量评分均为 4/4。
课程资料和预期约束为固定评测输入，这些结果只覆盖上述用例。

对照当前产品默认方案时可以指定两组，模型、目标和教材保持一致。命令固定串行运行。

~~~bash
OLLAMA_REQUIRE_GPU=true AGENT_COLLABORATION_MAX_PARALLEL=1 \
flock .eduagents-check.lock python -m eval.run_agent_ablation \
  --ollama-model qwen3:4b-instruct-2507-q4_K_M --golden eval/golden_set/plan-constraints.jsonl \
  --architecture direct --architecture default --repetitions 1 --output /tmp/eduagents-paired-plan.json
~~~

在 RTX 5060 Laptop 上，以 Qwen 4B Q4_K_M 和 8192 token 上下文进行 12 题配对实验时，两组均生成了 12 份草案。
直接生成有 8 份出现先练后学，6 份超出每日预算。按天数、预算、授权引用、学习顺序和可观察验收逐项核验，
直接生成 0/12 份全部通过，默认 guided 12/12 份全部通过。两组的同模型匿名裁判都给 12/12 份及格；
只用裁判分数会漏掉这些失败。guided 的 12 次交付共用 75 次生成调用，每份 6.25 次，
另有 12 次评审调用。直接生成每份用 1 次生成、1 次评审。题目由项目作者设计，每题每组各一次。 再单独重复一轮 guided，仍有 12/12 通过，共 77 次生成调用。

单次活动生成可用 `--architecture activities` 加入对照。它复用 Guided 的教材上下文、提交工具、
编排器和校验，只发送一次生成请求。报告区分五项原有程序约束、明确要求覆盖、模型裁判结果、生成
Token 和到达草案的耗时。草案确认和评审单独计时。以下命令将原 12 题和四道新增自编题一起运行。

~~~bash
suite=$(mktemp)
cat eval/golden_set/plan-constraints.jsonl eval/golden_set/plan-activities-holdout.jsonl > "$suite"
OLLAMA_REQUIRE_GPU=true HARNESS_CONTEXT_WINDOW_TOKENS=8192 EDUCATION_PROMPT_VERSION=edu-v2 \
flock .eduagents-check.lock python -m eval.run_agent_ablation \
  --ollama-model qwen3:4b-instruct-2507-q4_K_M --golden "$suite" \
  --architecture direct --architecture activities --architecture default \
  --repetitions 1 --output /tmp/eduagents-plan-activities.json
~~~

在已发布的 `94a4a53` 上复测原 12 题时，默认 Guided 通过 12/12，共用 26 次生成调用。
加入要求覆盖检查后，同模型对照中单次活动生成通过原题 10/12、新题 2/4，Guided 分别通过 12/12 和 3/4。
DeepSeek Flash 关闭思考后通过了两道定向活动返工题。默认架构保持 Guided。[评测记录](../eval/results/coverage-and-retrieval.json)

### DeepSeek Flash 计划对照

2026 年 12 月 11 日，使用 DeepSeek Flash、`edu-v2` 和官方 SDK `0.2.2rc2`，
在四道计划题上各运行一次。三组使用同一模型和教材片段，评审也使用 DeepSeek Flash。
每组的生成开销单独计量。

| 方案 | 程序约束及明确要求均通过 | 草案生成调用合计 | 到达草案的中位耗时 |
| --- | --- | --- | --- |
| 直接生成完整计划 | 1/4 | 4 | 4.29 秒 |
| 单次生成活动后由程序排课 | 4/4 | 4 | 1.85 秒 |
| Guided Harness | 4/4 | 19 | 9.86 秒 |

四题使用固定教材片段，耗时覆盖云模型和评测运行，生产检索与数据库确认另行验证。
Guided 的三份草案出现工具参数或活动校验错误，经过返工通过。
同模型裁判给三组都判为 4/4 及格，程序检查识别出了直接生成的三个失败。
实验覆盖自编题，采用每组每题一次请求序列。[逐题数据和输入指纹](../eval/results/coverage-and-retrieval.json)

~~~bash
PLAN_GENERATION_MODE=guided EDUCATION_PROMPT_VERSION=edu-v2 AGENT_COLLABORATION_MAX_PARALLEL=1 \
flock .eduagents-check.lock python -m eval.run_agent_ablation \
  --live --golden eval/golden_set/plan-activities-holdout.jsonl \
  --architecture direct --architecture activities --architecture default \
  --repetitions 1 --max-calls 90 --max-cost-cny 2 --output /tmp/suwen-deepseek-plan.json
~~~

确认保存的恢复测试使用原生 SDK 和隔离数据库。测试在确认检查点提交后、计划事务提交前注入故障，
重启 API 运行时，再并发发出两次确认。检查点保留原稿，恢复过程复用计划 ID 和已确认内容。

~~~bash
make test-integration TEST=tests/integration/test_harness_recovery.py::test_confirmed_plan_survives_failed_save_restart_and_concurrent_replay
~~~

在框定教材索引与模型后，可独立测候选深度和引文选择。该脚本在导入收据所指向的 Milvus 课程上
比较三组设置，逐题记录稠密、稀疏、融合与最终排名，分别统计回答生成和引文选择的模型调用。
GPU 计时题还记录两段标注原文的排名。默认跑完整题集的检索与标记为 `live` 的问答。

~~~bash
flock .eduagents-check.lock python -m eval.compare_course_retrieval \
  --receipt "$COURSE_RECEIPT" --tenant-id "$COURSE_TENANT_ID" \
  --milvus-uri "$MILVUS_URI" --ollama-base "$OLLAMA_BASE_URL" --require-gpu \
  --output /tmp/eduagents-course-retrieval-comparison.json
~~~

向量库和嵌入保持一致时，可用官方 DeepSeek Flash、关闭思考模式复测回答。将密钥放在
`DEEPSEEK_API_KEY` 环境变量中，或使用已指向官方 API 的 `STANDARD_API_KEY`。
默认每路召回 64 个候选，最终每次检索返回 8 个片段。知识库工具单次最多执行 4 条查询，
每轮最多执行 12 条，累计保留 32 个片段。读取已找到的原文时单次最多返回 12 个片段。
评测入口默认沿用应用的窗口和返回片段数。复现此前的比较条件可传入
`--context-window-tokens 8192 --final-k 5`。报告会记录实际使用的值。

~~~bash
python -m eval.compare_course_retrieval --deepseek --profile 64 \
  --receipt "$COURSE_RECEIPT" --tenant-id "$COURSE_TENANT_ID" \
  --milvus-uri "$MILVUS_URI" --embedding-base "$OLLAMA_EMBEDDING_BASE_URL" \
  --case-id dl12 --case-id dl13 --max-calls 40 --max-cost-cny 1 \
  --output /tmp/eduagents-course-deepseek.json
~~~

问答在内存任务会话中串行执行。`wall_ms` 记录任务总耗时，`retrieval_wall_ms` 记录检索总耗时，
引文选择请求与网关模型调用分别统计。报告附上成功模型响应的耗时、Token 和思考响应数。
交并比分别检查完全重合和无交集的取值，GPU 计时同时检查异步原因和结束计时前的同步步骤。
快速课程问答的草案若被引用核验退回，Harness 会把检索到的原文与具体错误交给模型重新提交，修订后的草案再次核验。

真实课程旅程使用独立普通学生账号。将其凭据置于 `EDUAGENTS_JOURNEY_EMAIL`、
`EDUAGENTS_JOURNEY_PASSWORD`，也可以使用 `EDUAGENTS_JOURNEY_TOKEN`。每门课使用一个空白学员，
脚本通过 HTTP 上传教材、执行学习活动，只读学习数据库核对用量与掌握度审计记录。

~~~bash
flock .eduagents-check.lock python -m eval.run_learning_journey \
  --case eval/fixtures/learning_journey/lunar-geometry.json --output /tmp/eduagents-lunar.json
flock .eduagents-check.lock python -m eval.run_learning_journey \
  --case eval/fixtures/learning_journey/topographic-reading.json --output /tmp/eduagents-topography.json
~~~

同一入口还支持 `plane-mirrors.json` 和 `musical-rhythm.json`。每门课都有 18 项检查，包括打开出处、分级辅导、
独立作答、错题的 FSRS 复习、确认调课和重复确认。四门课程最终各通过 18 项，选定运行分别记录 35、38、40、37 次
已入账的语言模型调用，总计 150 次，不含嵌入、失败的供应商 HTTP 尝试及另行迭代的运行。
共核对 20 条掌握度记录，每条均对应本轮可验证作答或复习，额外和缺失记录均为 0。地形图课当时使用了范围较宽的“等高线”知识点。
教材、题集和作答由项目作者设计，结果衡量工作流交付与数据一致性。

天文首轮辅导报错，地形图首轮词表解析失败，光学首轮只有细知识点可用，审计脚本拒绝把它们冒充用户选定的章节。
修复后重新使用空白学员完成。最后冻结的音乐课首次调用即返回了正确的半拍算式，原评分器漏认 LaTeX 分数，记为 17/18；
统一分数表示后对同一份回答重评为 18/18。原始题目、判定词和课程讲义均保持测试前的内容。
各课程调用分布、对照与复评分数见[脱敏实测摘要](../eval/results/course-learning.json)。

模型预算按原预扣日期结算。Redis Lua 原子写入预算差额和待落账用量，Worker 每分钟重放。
PostgreSQL 通过用量 ID 去重，用量和钱包流水在同一事务提交。超过一小时仍缺少结果的
调用标为 `usage_unknown`，等待取得上游凭据，未确认费用保留估算。此恢复机制依赖 Redis 数据可用。

以下命令使用一次性 PostgreSQL、Redis 和可控模型响应复核跨工作流的故障。第一组从提交测验
走到确认学习计划，核对错答归属、改判后的失效和并发确认后的任务数。第二组模拟已输出部分内容的
模型流断开、API 账务事务提交失败，再由两个消费者重放同一条用量，检查数据库流水和 Redis 日预算。

~~~bash
make test-integration TEST=tests/integration/test_plan_reinforcement_evidence.py
make test-integration TEST='tests/integration/test_budget_e2e.py::test_interrupted_paid_stream_survives_failed_commit_and_concurrent_replay tests/integration/test_harness_recovery.py::test_parallel_api_runtimes_share_confirmation_lock_and_native_archive'
~~~

记忆回归使用合成数据，不调用真实模型、不写应用历史：

~~~bash
make eval-memory
make test-migration TEST=tests/integration/test_migration_0041.py
~~~

### Memory 注入与模型消息边界（2026-12-13）

基线 `57473a67f0c6c593a55d821d83c37f016aaabd6a` 的 Guided Plan 首次请求只提供任务输入，
长期 Memory 要等模型主动调用工具；当前在 `GuidedPlanTools.prepare_context` 预取授权
Memory，经版本/来源和原生代际依赖登记后，放入 User `input.historical_memories`。
上限为 2 条、每条 600 字符、完整 JSON 6000 字符及上下文预算，4 秒超时。
关闭个性化不读，无匹配或普通检索错误降级并留 trace；已经撤销的上下文停止旧执行。
规划的普通 Memory 快照故障也可降级，独立的 PG 准入/代际检查不能降级。
目标起步计划及团队辅助角色不注册课程 Memory 工具、不预取；恢复准入复核已登记的
Memory 版本、有效期和课程范围，受影响时保留合法 State/Pending、重建原生 Session。
同一查询默认复用预取并只回已有 ID，显式 limit 可重新读取，避免重复全文注入。
本轮目标、课程、时间预算优先于历史观察；正式学习证据保持权威，矛盾需澄清/验证，
Memory 不改 BKT/FSRS，也不保存完整 Plan。

实际模型 messages 的变化如下；角色数组包含 SDK 的宿主策略和任务数据，不代表新的 Runtime：

| 路径 | 修改前 | 修改后 |
|---|---|---|
| Guided Plan | 静态 System + User 任务输入，无预取 Memory | 相同角色，User `input.historical_memories` 独立数据 |
| 普通聊天 | System 拼入动态画像和本轮教材 | System 静态规则，User `chat_reference_context` 数据，再接本轮用户原话/图片 |
| 课程 QA | System 拼入动态画像 | System 静态规则，User `input.profile_context`；教材仍经授权证据工具返回 |
| Reflection | 单个 User 拼规则、词表、聊天 | System 提取规则 + User JSON `knowledge_components`、`messages` |

Reflection 的消息数据带 source_message_id、kb_ids、offset 和原话；模型输出仍由既有
真实来源、逐字原话、课程、Revision、删除水位和游标事务核验。
普通聊天的本轮画像/教材仅临时投影到每次模型请求，不把原文写入 SDK 归档。
真实 SDK 复现过将教材正文写入归档后第二轮取消 KB 范围仍带入的缺陷，改为临时投影后
两轮恢复与工具迭代回归通过。已生成的历史回答按原有聊天保留规则保留。

复现首次原生 SDK 请求（固定 Memory、可控模型，不调用真实 LLM）：

~~~bash
export LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib
PYTHON=/home/shunw/miniforge3/envs/eduagents/bin/python
$PYTHON -m eval.capture_plan_memory_messages --output /tmp/guided-memory-messages-after.json
INTEGRATION=1 PLAN_MEMORY_MESSAGE_CAPTURE=/tmp/guided-memory-pg-after.json \
  $PYTHON -m pytest tests/integration/test_plan_memory_prefetch.py -q
$PYTHON -m pytest tests/unit/test_plan_memory_prefetch.py tests/unit/test_chat_message_boundaries.py \
  tests/unit/test_reflection.py -q
INTEGRATION=1 $PYTHON -m pytest tests/integration/test_chat_reference_context.py \
  tests/integration/test_memory_async.py tests/integration/test_memory_context.py -q
~~~

基线与当前代码的实际首轮 messages、PG 授权样例、Reflection 和聊天/QA 请求保存在
[配对消息报告](../eval/results/memory-context-messages-20261213.json)。相同固定目标和时间
预算下，基线 Memory 检索 0 次、当前 1 次，模型均调用 2 次并交付 awaiting_confirmation，
服务端预算仍为每日 0.5 小时。所有模型响应来自可控网关，费用 0；这些结果验证消息构造和
业务约束，未测真实模型的教学质量、注入抵抗力、生产延迟或整体效果提升。

最终全量单测 **1090 passed**（211.08 s）；真实 PG/Redis/Milvus 的全量集成
**297 passed、24 skipped**（311.80 s）。23 项跳过需显式开启 MIGRATION_TESTS，
1 项需性能评测开关，不计为通过。全量收集后新增的两项旧归档恢复用例单独执行，
**2 passed**（13.99 s）：旧目标起步计划的 Memory 归档及自然 TTL 过期归档均在准入时
换代重建，首次新模型请求没有旧 Memory 或受其污染的上下文。
Ruff、compileall、文档链接、diff 检查通过，Alembic head 仍为 0045，本轮无 Schema 迁移。

~~~bash
EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 $PYTHON -m pytest tests/unit -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  $PYTHON -m pytest tests/integration -q -rs
INTEGRATION=1 $PYTHON -m pytest \
  tests/integration/test_memory_context.py::test_old_goal_only_memory_archive_rebuilds_without_reinjecting_course_observations \
  tests/integration/test_memory_context.py::test_expired_memory_archive_rebuilds_at_admission_without_a_control_operation -q
~~~

源码入口为 [GuidedPlanTools.prepare_context](../packages/core/src/eduagents_core/education/guided_plan.py)、
[EducationTools.prefetch_memories](../packages/core/src/eduagents_core/education/toolkit.py)、
[聊天 User 数据构造](../apps/api/src/eduagents_api/routers/chat_support.py)、
[HarnessGateway.configure_chat](../packages/core/src/eduagents_core/harness/gateway.py)、
[Reflection messages](../apps/worker/src/eduagents_worker/reflection.py) 及
[原生上下文准入](../apps/api/src/eduagents_api/memory_context.py)。
删除长期记忆不删除原始聊天或已确认 Plan；运行中纯时间跨过 TTL 未逐次扫描，恢复时复核。

### Memory 生命周期和上下文代际（2026-12-13）

原有 13 个案例保留，扩展为 22 个，增加删除当前 Head、裁剪后不复活、新事件同原话、
课程范围删除及纠正冲突。相同 22 个受控输入，保存的旧实现通过 15/22，当前实现通过
22/22；正例 Recall@4/MRR 从 0.88889 到 1，正例返回 Precision 从 0.83333 到 1，
13 个应为空的案例中错误召回从 5 到 0。旧 13 条在修改前全部通过。这些输入含明确的
Head 边界标注，旧代码忽略该标注；这是项目自己的合成正确性回归，不能推广为真实模型
质量或生产召回率。[完整配对结果](../eval/results/memory-lifecycle-and-context-20261213.json)
同时保存首次慢实现及受并发影响的中间性能记录。

实际写入链为聊天 `_maybe_enqueue_reflection → request_reflection` 提交目标范围，再由
ARQ `reflect_session → persist_learner_insights/persist_events` 核对原话、事件幂等、Head
和容量。Tutor 使用稳定请求事件经 `apply_tutor_summary` 写入；偏好建议使用相同 admission，
不成为正式 BKT/FSRS 证据。向量 pending 由 `reconcile_memory_work → embed_learner_memory
→ precompute_memory/_finish_embedding` 领取 lease、锁外计算并以条目版本写回。

读取链为 `EducationTools.search_learning_memories → LearnerMemoryService.search → 精确
来源核验 → register_dependencies → 原生 Harness`。控制操作在用户锁内撤销来源及更新
受影响上下文代际；`HarnessGateway` 在模型/工具边界及等待中检查代际，Checkpoint 通过
`PostgresTaskStore._save` 条件更新，聊天回答和正式 Plan/Quiz 写入在事务内再次检查。
使用 SDK/runtime `0.2.2rc2` 公开 Session 接口，不修改原生日志格式或 Compaction 文件。

使用隔离 PostgreSQL 18.4、固定向量 Stub 测得下表。客户端为 WSL2、Intel i7-14650HX、
12 个可见逻辑 CPU，并发 1；100 条记忆，5 次冷查询，每次冷查询后重复 6 次，共 30 次。
测试环境使用 NullPool，未采样真实 Embedding 服务或 GPU，延迟不能代表生产连接池。

| 查询阶段 | 旧 P50 / P95 ms | 最终 P50 / P95 ms |
|---|---:|---:|
| 冷查询（5） | 63.27 / 90.62 | 43.65 / 55.05 |
| 冷查询后重复（30） | 37.78 / 59.60 | 50.32 / 113.82 |
| 全部向量预计算后（30） | 未测 | 47.35 / 70.98 |

旧冷查询每次 26 次 Embedding 调用/101 个文本，最终有词法命中的冷查询为 0；最终未
预计算的重复查询同样走词法。后台预计算 100 条耗时 4991.71 ms，共 100 次/100 文本，
其后每次查询计算 1 个 Query 向量。后台成本与查询成本分开，不据此宣称总体模型调用或
费用更低。生成模型调用为 0，Stub 费用为 0。热查询出现回归，尚未证明整体性能提升。
第一轮实现的冷 P50/P95 为 150.49/151.25 ms，重复查询为 167.88/320.20 ms；修正了
每次词法命中仍补算向量的路径。并发 PG 测试期间的中间样本单独标识，不用于最终比较。

复现命令（在仓库根目录，测试创建独立 PG/Redis 资源）：

~~~bash
export LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib
PYTHON=/home/shunw/miniforge3/envs/eduagents/bin/python
git show f9cef24dccf2139a61568cf64b21d4ce6450abe6:packages/core/src/eduagents_core/education/memory.py > /tmp/suwen-memory-before.py
$PYTHON -m eval.run_memory_eval --baseline-source /tmp/suwen-memory-before.py --output /tmp/suwen-memory-before-extended.json
$PYTHON -m eval.run_memory_eval --output /tmp/suwen-memory-after-quality.json
INTEGRATION=1 MEMORY_BENCHMARK_OUTPUT=/tmp/suwen-memory-after-perf.json \
  $PYTHON -m pytest tests/integration/test_memory_performance.py -q
EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 $PYTHON -m pytest tests/unit -q
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  $PYTHON -m pytest tests/integration -q
MIGRATION_TESTS=1 $PYTHON -m pytest tests/integration/test_migration_memory_lifecycle.py \
  tests/integration/test_migration_0043.py tests/integration/test_migration_0042.py -q
~~~

旧 22 条基线命令因预期失败用例返回 1；最终质量命令返回 0。全量单测 1045 passed
（194.22 s）；真实 Milvus 的全量集成 286 passed、24 skipped（244.08 s）。新增真实
PG+DSH 用例控制检索/生成期间删除、旧 Checkpoint、Compaction、无关会话恢复、正式
Plan/Quiz 写入和确认恢复；原 Quiz/练习推荐/评分/BKT 的 37 项定向回归也通过。
首次全量暴露了通用 SSE 将 `context` 元数据误判为结束的问题，修正后全量通过。
真实 0043→0044→0045 回填/RLS/空 Head 与降级、重新升级及旧 Embedding/协作者迁移
合并 3 passed；补充降级防回灌水位后再次验证 3 passed（12.59 s）。最后补测暂停/恢复后台工作、原偏好及问答画像回归，26 passed
（28.60 s）。Ruff、编译、Web lint/TypeScript、文档链接及 diff 检查通过，Alembic 单一 head
为 0045。

迁移前暂停 API/ARQ 写入，保留按现有数据保留政策处理的数据库备份后执行
`python -m alembic upgrade head`，核对唯一事件、Head、RLS 和既有草案，再启用新代码。
本次只对隔离数据库迁移，没有对服务器业务库部署。旧缺失来源无法凭空补建；历史归档
依赖未知，恢复时保守重建。回滚需先停新 API/ARQ，再 `alembic downgrade 0043` 并恢复
旧代码（这是当时0045 head的历史步骤；当前须先按上文处理0047/0046）；降级保留历史失效状态和合法 State/Pending，设置全局提取水位防止旧代码从历史
聊天回灌已删除内容，清空无法受代际保护的原生 Archive，
不默认长期备份含已删除记忆的旧归档。

边界包括：TTL 在治理扫描前的既有运行上下文窗口；子 Agent 的依赖传播有实现但尚未做
独立撤销竞争实验；已发送 token 不能撤回；外部 Embedding/本地线程在客户端取消后可能
继续物理计算，数据库 lease/CAS 只保证旧结果不会覆盖新版本。模型提取提示词最多列
500 个可见知识点，真实质量、费用和生产热延迟仍需要独立评测。
比较前校验候选声明的父版本；调优和留出输入不得重复。真实费用、按任务质量及失败原因
写入 JSON 报告，桩模型不会生成有效质量分数。质量比较仍需要教师检查实际教学表现。

采纳候选时将经过审查的 JSON 放入 core 的 `education/prompt_versions/`，新增版本而不覆盖
旧版本，完成检查后用 `EDUCATION_PROMPT_VERSION` 选择它。原任务固定旧教学版本，当前权限
规则仍重新计算；恢复所需的旧版本缺失或内容被修改时明确报错。回滚选择旧版本即可。
修改工具协议或权限需另改业务代码和相应测试，不通过候选教学提示词改变。

集成测试：

~~~bash
make test-integration
make migration-check
~~~

集成测试会创建名称随机的临时 PostgreSQL 数据库、临时 Redis 和对象目录，并在结束后清理。
fixture 会拒绝远程数据库和无法确认名称的连接，不会清空本地开发库 `eduagents`。模型、
嵌入、重排和邮件在测试中使用开发替身。

单个迁移测试：

~~~bash
make test-migration TEST=tests/integration/test_migration_0029.py
make test-migration TEST=tests/integration/test_migration_0038.py
make test-legacy  # 0039真实旧归档回归已隔离到tests/legacy
~~~

0038 新增普通练习/复习提交记录，运行更新后的 API 前执行 `make migrate`。
专项验证评分异常、并发提交去重、评分重试与账号生命周期：

~~~bash
make test-integration TEST=tests/integration/test_assessment_submissions.py
~~~

前端：

~~~bash
make test-web
~~~

该命令运行 Web 单测、TypeScript 和 ESLint。Web 单测按文件串行运行，生产构建用
`make build-web` 单独执行。单测、集成、迁移测试、评测入口和构建通过 Linux/WSL 的 `flock`
共用当前工作区的锁，即使从不同终端运行也会排队。可用 `make test-unit TEST=路径` 或
`make test-integration TEST=路径` 只验证改动涉及的测试。测试使用开发替身，不加载本地记忆
嵌入模型，Harness 默认两条顶层并发、一个协作子任务并发。同机的 API 和 Worker 启动时依次核验 Ollama 的实际显存驻留，启动核验结束即释放进程锁。

直接修改 `apps/web` 前先读
`apps/web/AGENTS.md`，并按要求查阅当前安装版本的 Next.js 本地文档。

## Migration 规则

1. 已提交的 migration 不修改；schema 变化新增 revision。
2. revision 链保持单一 head。
3. ORM、migration、API 类型和[数据模型](data-model.md)同步修改。
4. 新 migration 增加从旧 head 升级的专项测试。
5. 应用连接与 migration 连接分离；应用角色不得绕过 RLS。

常用命令：

~~~bash
make migrate
make migration-check
~~~

## 业务变更规则

- 资源查询必须带用户或机构所有权边界。
- pending 或未核验内容不得进入 FSRS、掌握度、成长分析和推荐。
- 掌握度更新必须复用统一证据入口，不能新增第二套 BKT 写逻辑。
- 阅读、普通对话、模型小结、反讲反馈和计划任务完成不是掌握证据；只有普通练习作答、
  到期复习、核验后的真实作答及其申诉重判可以调用掌握度写入口。
- `p_mastery` 是包含先验的估计值；所有薄弱判断必须同时要求统一的 `evidence_state` 为
  `observed`，不能把 `unobserved` 或 `estimated` 显示成稳定薄弱。
- 评分、掌握度和错题等证据写入必须幂等，并在同一事务完成校验与保存。
- 新错误码同步 [API 契约](api-contract.md)、前端提示和测试。
- 前端模型长文本使用统一 Markdown 渲染器，短公式字段使用 `MathText`，页面不自行解析
  Markdown 正则。
- 学生核心工作流固定为 `/today`、`/courses`、`/practice`、`/plans`、`/growth`；`/chat`
  是上下文学习工具，新增能力应归入已有用户目标，不能重新扩张为平级页面。
- 异步请求和 SSE 在跨知识库、资源、计划或路由时必须有 request/scope guard。

## 常见故障

| 现象 | 处理 |
|---|---|
| Python 环境检查失败 | 确认已激活 Python 3.12 环境且 `PY_ENV` 指向该环境，再运行 `make env-check` |
| API 报缺表或列 | `make migrate && make migration-check` |
| PostgreSQL/Redis 未就绪 | 检查开发服务进程和连接地址。容器启动时可用 `docker logs` 查看日志 |
| Milvus 未就绪 | 检查容器健康、SSH 转发和 `MILVUS_URI`，复核 `/api/health/ready` |
| 异步任务不执行 | 确认 `make worker` 进程和 API ready 心跳 |
| Web 类型或构建异常 | `cd apps/web && npm ci && npm run build` |
| 页面认证异常 | Web 与 API 都使用 `127.0.0.1`，保持 cookie 同源口径 |
| 检索始终零命中 | 用 `scripts/check_vector_drift.py` 检查 PG 与当前向量库是否脱节 |

向量对账使用显式目标和有读取权限的 DSN。

~~~bash
export READONLY_DATABASE_URL='<PostgreSQL DSN>'
export READONLY_MILVUS_URI='http://127.0.0.1:19530'
export READONLY_MILVUS_COLLECTION='eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1'
python scripts/check_vector_drift.py
~~~

旧 Qdrant 诊断仅使用 `python -m scripts.legacy.diagnose_pending_cleanup`；正式修复、漂移审计和清理诊断要求显式 Milvus URI 与 Collection，无自动回退。

## 提交前

~~~bash
git status --short
git diff --check
make docs-check
make lint
make compile
make test-unit
make test-integration
make migration-check
make test-web
~~~

更新受影响的 README 或现有指南，并在 Pull Request 描述中附复现命令和验证结果。临时评测输出保存在独立目录。


## 原生 MCP、Skill 与常驻 Runtime（本次集成）

SDK / Runtime 保持 `0.2.2rc2`，Python MCP 固定 `1.30.0`。安装和镜像构建从固定依赖与包内
插件/Skill 资源获得全部能力，运行时不执行网络插件安装。无需新数据库或新服务容器；
PostgreSQL head 仍为 `0052`，没有 Schema 迁移，也未修改服务器用户或教材。

环境配置：`HARNESS_NATIVE_EXTENSIONS_ENABLED=true`、`HARNESS_RUNTIME_MAX_INSTANCES=8`、
`HARNESS_RUNTIME_IDLE_SECONDS=300`、`HARNESS_MCP_TIMEOUT_SECONDS=30`、
`HARNESS_TOOL_OUTPUT_MAX_CHARS=32000`、`EDUCATION_PROMPT_VERSION=edu-v3`。
这些是运行时实例/请求/输出预算，不是容器 CPU 或内存硬限制。原有窗口、Compaction 和归档
预算保持各自含义。已有任务保留保存的 Prompt Bundle 版本；更改环境不会改写历史草案。

API 启动仍为 `uvicorn eduagents_api.main:app --host 127.0.0.1 --port 18000`；Worker 仍使用原有
ARQ 命令。Web `/mcp` 同源代理到 API `/mcp`，独立标准 MCP Client 也可直连 API。使用现有
有效 access token 的 `Authorization: Bearer ...`，不接受模型传入的 user_id/tenant_id。
原生 Client 的临时回环地址和随机凭据由宿主配置，不接受模型动态注册服务器。

标准工具包括课程列表、课程检索/原文阅读、Memory、正式学情/偏好、近期错题、评分、薄弱点、
到期复习、正式计划/进度/安排和待确认任务。课程任务只暴露已有授权能力；MCP 不发布计划、
评分或提交作答。没有数据返回空集合；异常/超时返回可观测错误，过长结果要求缩小读取范围。
到期复习复用已有今日队列，课程过滤后的队列不是完整全课程到期总数。

六个 Skill 位于 `packages/core/src/eduagents_core/harness/skills/*/SKILL.md`。官方 Provider
只扫描此受控目录。原生 `skill` 负责加载正文，Python 不实现 Skill Loader；没有附属资源文件，
不开放服务器文件系统。教学策略从新 `edu-v3` 精简 Prompt 按需转入 Skill，引用真实性、
BKT/FSRS、事务、状态转换、用户确认和 Memory 生命周期仍由原实现负责。

部署更新需要在服务器工作目录取得本次 Commit，将上述变量写入既有 `runtime.env`，构建
`compose.app.yml` 中的 API/Web 镜像，并受控重启 API、Worker、Web。不要删除数据目录、
旧教材集合、业务表或 Harness 归档。本轮只完成源码、安装包和 Compose 配置验证，未重启
服务器的现有演示服务。回滚可重建升级前镜像并恢复环境配置；不需要 Alembic downgrade。
旧代码恢复包含新扩展事件的归档尚未做回退演练，必要时以新 Session 保留合法业务 State 重建，
不能自行编辑 SDK 日志或 Base64 归档。

空闲 Runtime 释放请求、工具、授权和 Guard 闭包；Native Session 文件只在其私有临时目录内。
关闭/失效会清理这些文件和 MCP Listener。固定 Native ID 的共享 cwd 为空目录，为避免另一
Worker 恢复时被删除而保留；它不保存会话或记忆。删除长期 Memory 不等于删除原始聊天历史。
已发送的流式内容和外部客户端保存的返回值不在此撤销范围内。

验证明细见 [本次真实测试记录](final-audit/test-report.md#原生-mcp-skill-与-runtime-集成验证)。


### 原生集成的审查补修

入场 `context` 只携带宿主身份 state；压缩进度使用独立 `compaction`，对外仍发送
`node_update` 的 `node=compaction`。不可把压缩状态当作入场 state 或已完成业务结果。
Host/MCP 的生命周期由原生授权/完成回调统一发布，可信业务 delta 在完成检查后转发；
不要重复显示复用 handler 的 Host 节点，也不要丢失证据卡片。

LearningData 通过构造参数接收 Redis 和 Settings，API/Worker 使用同一业务时钟，公开 MCP
为每次调用建立绑定。回收器在注册表锁外执行验证和进程关闭，再核对条目及最近使用时间；
关闭中的实例继续计入容量，并由 Manager 负责取消/退出时收尾。关闭失败保持错误和占用，
应排查或重启。巡检频率不保证撤销在某个固定毫秒内完成，必要边界的持久代际检查仍是
正确性保障。此补修无需数据库迁移；实际验证与剩余 online smoke 边界见 test-report。


### 当前 cpu1 已部署版本与在线验证

上文“尚未重启服务”为原集成阶段的历史记录。当前 API/Worker/Web 已部署
`054859c78f0e5f426a72e99b563cecee95439717`，版本化 release 的 current 已切换，
开启原生扩展和edu-v3，SDK/runtime仍0.2.2rc2、DB head仍0052。
真实 deepseek-flash 已完成自主 Skill/MCP、跨进程同Session恢复与教材问答引用；
不采用新的CPU/内存硬配额，没有删除历史用户、教材、Memory或原生归档。
实际命令、逐请求延迟、资料不足失败案例及旧镜像回滚见
[在线实测与部署报告](final-audit/native-live-deployment.md)。
