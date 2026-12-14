# cpu1 服务器迁移与单用户整理实录

日期：2026-12-14（Asia/Shanghai）。分支：`course-learning`。
运行镜像源码提交：`a767254be1cccd79f39d6443f7f6335e1e004ede`。
本次用户明确要求全部改用服务器、不做备份、删除过时环境，并只保留一个有效应用用户。
本记录是 S0—S7 交付后的实际部署记录；此前审计中的“未部署/未删除历史数据”是当时的执行边界。

## 实际状态

| 项目 | 已完成结果 |
| --- | --- |
| 服务器 | cpu1，4 核 ARM aarch64，23974 MiB 内存 |
| 应用 | API、ARQ Worker、Next.js Web 已启动，镜像为 `suwen-ai-backend:a767254` / `suwen-ai-web:a767254` |
| 数据库 | PostgreSQL 18，Alembic `0042 → 0051`，应用继续使用非 superuser、非 BYPASSRLS 的 `edu_app` |
| Redis | 专用 Redis 8，保留认证，服务端回环端口 16379 |
| 向量与模型 | Milvus 3.0.7 / pymilvus 3.0.4，BGE-M3 1024 维；服务器 CPU Ollama |
| 应用用户 | 1：`agent-demo@eduagents.cn`，显示名“Agent 学习者”，原 student 角色及密码未修改 |
| 正式数据 | 3 个知识库、25 份文档、5055 个父子块记录、1 个学习计划、2 个 Harness 会话 |
| 检索索引 | 原生 BM25 集合 3428 个有效当前子块；稀疏、Dense 和标量索引均 Finished，无待索引行 |
| 向量漂移审计 | 3 库全部健康；缺失、冗余、错误租户、畸形点、文档不一致及审计错误均为 0 |
| 注册 | `REGISTRATION_MODE=closed`，真实注册接口返回 403，未发邮件 |
| 付费调用 | 本次迁移和验证未调用付费模型、SMTP 或支付服务；未使用子智能体 |

保留深度学习、高数和该账号自己的 AI Agent 课程。两套教材的知识库、文档、Chunk、
知识点及依赖边所有权已转移到保留账号，原文件目录同步移动；保留账号原有计划及会话不变。
另 11 个账号及其废弃业务数据已删除，随后发现并删除了 24 道无人引用的旧租户孤立题目。
逐表检查 `user_id` / `tenant_id` 后，不存在其他用户所有权记录。

## 索引迁移

旧服务器 IP 集合仅有 16 点，无法覆盖当前教材。因此先停止两套旧应用的 API、Worker、Web，
冻结写入，捕获 PostgreSQL 当前发布版本子块快照，再创建版本化集合
`eduagents_chunks_bm25_v2_ollama_bge_m3_v1`。

新集合使用 `search_text = heading_path + 子块正文`、Jieba Analyzer、BM25 Function、
`SPARSE_INVERTED_INDEX` / `BM25`，Dense 保留 HNSW / COSINE。
文档 ID、父块 ID、课程、租户、原文、页码、知识点、文档版本及入库任务元数据均逐条校验。
检索文本按 UTF-8 字节检查 65535 上限；本次 3428 点均满足限制。
共享集合的 IDF 和长度统计由 Milvus 维护，作用域是集合语料；课程或租户过滤不提供独立 IDF。

最初启动 CPU 重算后，发现本机保留的 3374 条教材 Dense 可以复用：
全部 Chunk ID、文档、课程、父块、标题及正文匹配，16 个独立重算样本的最小余弦相似度
为 `0.99994827`，维度一致。旧服务器 16 点的模型空间核对余弦为 `1.0`。
完成批次恢复了此前已入库的 384 点，复用 3011 点，只新增 33 条 Embedding 输入，
另有模型空间校验请求；中断前已重算 384 点，停止时的在途请求未单独计量。
因此本次不能表述为“零 Embedding 调用”。完成批次耗时 45.38 秒，未将此前中断耗时算入。

新集合全部 3428 点的元数据、float32 Dense 哈希与预期一致，重新读取的 PG 快照未变化。
原生 BM25 冒烟查询成功后才切换配置并启动新应用。
所有 25 份当前教材原文件均存在，且与项目使用的 xxHash64 内容指纹匹配。
按用户最新清理要求，验证完成后已删除旧 IP 集合，清空 retired 配置，并删除临时 Dense 传输文件。

语义答案缓存保持独立集合
`eduagents_chunks_bm25_v2_ollama_bge_m3_v1_answers`，使用 Dense HNSW / COSINE。
真实 Schema 验证无 BM25 Function、无 sparse / search_text 字段；没有把缓存迁为全文索引。

## 本次源码修补与调用链

部署构建发现旧后端 Dockerfile 没有复制 `prompts/`、`eval/`，导致反思提示词及评测输入不在镜像。
`deploy/Dockerfile.backend` 已增加两项 COPY，`.dockerignore` 排除 `eval/results`。
ARM 服务器实际构建并验证 `/app/prompts/chat_reflect.md` 与 `/app/eval/run_retrieval_eval.py` 存在，
`langgraph` / `qdrant_client` 不在正式后端依赖中。本次没有重新改写此前已经整改的业务实现。

当前调用链仍为：Web → FastAPI 权限校验 → DeepSeek Harness 原生循环 / EducationTools →
RetrievalService 的受控 Dense 与原始 Query BM25 并发 → Milvus → RRF / 已有后处理 →
受授权的教材证据。数据库是正式 Plan、BKT/FSRS、Memory 和任务状态的权威来源，ARQ 处理后台任务。
完整业务架构见 [architecture.md](architecture.md)，全部 34 条真实源码学习链路见
[learning-index.md](learning-index.md)，此前完整测试结果见 [test-report.md](test-report.md)。

## 实际测试

私有执行脚本及原始结果位于本机
`/home/shunw/.local/share/eduagents-migration/20261214/`；服务器迁移收据位于
`/home/ubuntu/suwen-ai-app/current/../`。这些收据只记录计数、哈希、Schema 和验证结果，不是数据备份。

| 命令 / 验证 | 实际结果 |
| --- | --- |
| 新 release 中 `docker compose -p suwen-ai-app -f compose.app.yml build api web` | 两个 ARM 镜像构建成功 |
| 新镜像执行 Alembic `upgrade head` | 0051；0048—0051 升级成功 |
| 受冻结保护的 `rebuild-server-index.py` | 3428 点完整校验成功；BM25 冒烟 5 命中 |
| `python remote_backend.py verify_server.py` | 三课程 × Dense-only / BM25-only / RRF 共 9 路通过；debug stages 与错误信息保留；6 次跨租户/知识库过滤为空 |
| 同一脚本真实 HTTP 检查 | live / ready / me / kb / plans / plan detail 均 200；ready 为 ok，Worker 心跳正常；Web 200；关闭注册 403 |
| `python remote_backend.py cleanup_data.py` | 25 文件 xxHash64 正确；清理 24 道孤立题目及旧 IP 集合；其他用户所有权记录 0 |
| 清理后再次执行 `verify_server.py` | 全部上述检查仍通过，向量漂移 0，无旧索引回退依赖 |
| `python remote_backend.py verify_answer_cache.py` | 真实独立 Dense 缓存 Schema / HNSW / COSINE 通过 |
| 本机真实 SSH 转发连接 | PG 0051、带认证 Redis PING、Milvus 3428 点均通过；Windows Web readiness 为 ok |

上述是部署回归和检索冒烟，没有重新执行完整 S0—S7 测试集或完整教材相关性评测。
此次检索检查显式关闭 Rerank 和本地证据模型调用，以验证三条检索路径及过滤；不能据此声称
最终回答质量提升、计算新的 Hit@K/Recall/nDCG，或给出可靠的 P50/P95。
一次清理后复查的单样本 Dense 冷查询为 2254.40 ms，BM25 为 7.68—9.46 ms；
其余 Dense 为 102.61—131.81 ms，RRF 为 102.52—160.91 ms，均非性能基准。
模型回答、流式生成及真实密码登录未在本次迁移回归中执行；me / 计划读取使用真实账号签发的短期测试 JWT。

验证脚本最初修正过导入路径、注册测试邮箱和 xxHash64 校验方式；首次本机 Redis 检查发现
转发 URL 丢失认证，恢复服务器认证信息后复测通过。Windows 19530 转发绑定失败后改用 29530，
未关闭认证或暴露数据库端口到公网。

## 已清理环境与日常使用

服务器：旧宿主 PostgreSQL 5432、Redis 6379、Qdrant 6333/6334 及其专用数据目录；
旧宿主 API/Web/Worker；旧 IP 集合、旧 release、重复部署源码、旧备份目录、临时 Dense 文件；
`suwen-ai-backend:local` / `:pre-vision` 与 `suwen-ai-web:local`。
旧 `/home/ubuntu/src/eduagent` 存在 16 个修改文件和未跟踪源码，未强制 reset 或删除这些改动，
仅删除其 node_modules、.next 和生成缓存。

本机：7 个苏问旧/测试容器、5 个专用 Docker 数据卷、旧 PostgreSQL 数据目录（含两个旧迁移测试库）、
旧 Redis 运行数据及 6 个过时镜像。未删除其他项目、D 盘共享模型目录或服务器 sub2api/Caddy 等服务。
清理后服务器约 21 GiB 内存可用；不是在双模型满载条件下测量。

Windows 终端：

```bash
ssh -N -T suwen-tunnel
```

浏览器：`http://localhost:13000`。本次已启动隧道，重启或关闭后重新执行即可。

| 用途 | 本机 SSH 转发端口 | 服务器回环端口 |
| --- | --- | --- |
| Web | 13000 | 13000 |
| API | 18000 | 18000 |
| PostgreSQL | 15432 | 15432 |
| Redis | 16379 | 16379 |
| Milvus | 29530 | 19530 |
| BGE-M3 Ollama | 11434 | 11434 |
| CPU Chat Ollama | 11436 | 11436 |

本机 `.env` 已安全替换为服务器连接配置，保留认证，不包含可用的管理员迁移连接。
日常开发建议 VS Code Remote-SSH 连接 `cpu1`，在服务器维护应用与入库任务。
服务器唯一活动源码入口为 `/home/ubuntu/suwen-ai-app/current`，根目录 Compose / runtime.env 链接到它。
服务维护：

```bash
cd /home/ubuntu/suwen-ai-app/current
docker compose -p suwen-ai-app -f compose.app.yml ps
docker compose -p suwen-ai-app -f compose.app.yml up -d --no-build api worker web
curl --fail http://127.0.0.1:18000/api/health/ready
```

## 保留边界

本次依照用户要求没有备份，已清理的账号、旧数据库和旧索引不保留数据回滚副本。
当前正式 PG 及教材原文件仍保留，可以重建当前检索索引；代码仍可从 Git 历史重新构建。
不要把这描述为可以恢复已删除用户历史数据。旧源码中尚未提交的改动仍需独立核对。
本次未测试重启后的 SSH 自动恢复，隧道采用手动重连；未验证 CPU Chat 的端到端质量或满载延迟。
