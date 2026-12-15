# MinerU 4.x ONNX Basic 与 Qwen3-Embedding-0.6B 升级及五维实测报告

日期：2026-12-15（Asia/Shanghai）。分支：`course-learning`。

本报告的 Gemini 历史数据已复核。当前修复与旧向量清理见 文末的审查修复记录。原始请求失败没有剔除；引用章节检查、真实答案支持度及容器内存测量应分别解释。
目标服务器：`cpu1`（ARM64 Neoverse-N1，4 vCPU，23974 MiB RAM，无 GPU，剩余磁盘约 30 GiB）。

## 一、运行环境与资源策略变更

1. **取消全部服务资源上限**：
   - 已移除 [compose.core.yml](../../compose.core.yml)、[compose.milvus.yml](../../compose.milvus.yml)、[compose.embedding.yml](../../compose.embedding.yml)、[compose.app.yml](../../compose.app.yml) 及新增 [compose.mineru.yml](../../compose.mineru.yml) 中的全部 `mem_limit` 与 `cpus` 限制。
   - 线上全部运行容器经 `docker inspect` 核验：`HostConfig.Memory = 0`、`HostConfig.NanoCpus = 0`。
   - 为避免单机 ARM64 重启时嵌入式 etcd 选举竞态，已在 [compose.milvus.yml](../../compose.milvus.yml) 配置 `heartbeat-interval: 1`、`election-timeout: 5`。
2. **删除服务器本地 Chat 模型**：
   - 已从 [compose.app.yml](../../compose.app.yml) 移除 `chat` 服务与 `chat_models` 卷，并在 `cpu1` 删除 `suwen-ai-app-chat-1` 容器与 `suwen-ai-app_chat_models` 卷（清理 `qwen3:4b-instruct-2507-q4_K_M`，释放约 2.5 GiB 磁盘），同时设置 `OLLAMA_CHAT_MODEL=` 与 `RETRIEVAL_LOCAL_EVIDENCE=false`。
3. **最终运行环境仅保留单一默认 Embedding 模型**：
   - 正式切流并完成五维验证后，已在 `suwen-ai-embedding-ollama-1` 删除 `bge-m3:latest`，`ollama list` 仅保留 `qwen3-embedding:0.6b`（1024 维）。

## 二、文档解析与向量空间升级实现

### 1. MinerU 4.4.6 ARM64 CPU（ONNX Basic）独立服务与分层路由

- **版本与依赖核验**：采用稳定版 `mineru==4.4.6`（`mineru-kit` API 服务），基于 `onnxruntime` CPU 执行 Basic 模式（PP-DocLayoutV2 版面检测 + PP-OCRv5 文字识别 + PP-FormRec 表格识别 + PP-FormulaNet 公式识别），镜像 [Dockerfile.mineru](../../deploy/Dockerfile.mineru) **零 PyTorch / CUDA 依赖**，模型权重约 839 MiB，无任何 GPU 默认执行路径。
- **进程与容器隔离**：
  - 知识库 PDF 入库在 ARQ Worker 中通过异步 HTTP 客户端 [mineru_client.py](../../packages/core/src/eduagents_core/document_recognition/mineru_client.py) 调用独立容器 `suwen-ai-mineru-mineru-1`（`127.0.0.1:18600`，`ipc: host`，`nice -n 10`，`OMP_NUM_THREADS=2`，并发度 1）。
  - 聊天与错题附件解析入口 [chat_attachments.py](../../apps/api/src/eduagents_api/routers/chat_attachments.py) 改为 `asyncio.create_subprocess_exec` 独立子进程执行，**不在 FastAPI 请求线程内直接解析文档**。
- **按页分层路由**（[pdf.py](../../packages/core/src/eduagents_core/document_recognition/pdf.py)）：
  - **普通文字页（Lightweight）**：文本层完整且无复杂表格/公式/扫描特征的页面走轻量原生路径，通过字号分布保留 `# / ## / ###` 标题层级，0 模型调用。
  - **扫描件、复杂表格、数学公式页（MinerU Basic）**：仅将命中特征的页码（`page_range`）提交至 `MinerU` Basic 模式，优先消费 `structured_content.json` 结构化节点，保留 1-based 物理页码、标题层级（`heading_level`）、表格（HTML 转标准 Markdown 表格并携带 `[表格]` 语义）、公式（`$$ ... $$` LaTeX）及题注。
  - **视觉 API 按需补充与兜底**（[vision.py](../../packages/core/src/eduagents_core/document_recognition/vision.py)）：不再默认调用视觉模型整页转写复杂页面；仅在开启图表语义补充（`PDF_VISION_CHART_SUPPLEMENT=true` 且检测到复杂图表）或 `MinerU` 解析失败/不可用时按需回退。
  - **下游兼容**：完整保持现有 [ingestion.py](../../apps/worker/src/eduagents_worker/ingestion.py) 父子分块、版本化发布（`Document.version` / `published_version`）、引用核验、任务认领与分钟级异常恢复机制。

### 2. Qwen3-Embedding-0.6B（1024 维）指令规范与全量重编码

- **Query / Document 严格区分**（[providers.py](../../packages/core/src/eduagents_core/embedding/providers.py)）：
  - **Document 编码**（教材子块入库、知识点归一化 [normalizer.py](../../packages/core/src/eduagents_core/kc/normalizer.py)、学习记忆落库 [learner_memory.py](../../apps/api/src/eduagents_api/learner_memory.py)）：直接编码原始文本，不加指令前缀。
  - **Query 编码**（RAG 检索 [service.py](../../packages/core/src/eduagents_core/retrieval/service.py)、语义答案缓存查询 [answer_cache.py](../../packages/core/src/eduagents_core/cache/answer_cache.py)、学习记忆语义召回）：统一使用 Qwen3 官方英文检索指令格式：
    `Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:<query>`
- **缓存与向量空间隔离**：
  - RAG 新集合：`eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1`（HNSW/COSINE 1024 维 + Jieba 原生 BM25）。
  - 答案语义缓存新集合：`eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1_answers`，且 `_space` 纳入 `embedding_query_instruction`。
  - LearnerMemory：`embedding_namespace` 纳入模型名、维度与 `embedding_query_instruction`，自动隔离旧命名空间向量。
- **全量重编码与回滚保留**（[reencode_milvus_embeddings.py](../../scripts/reencode_milvus_embeddings.py)）：
  - 对 PostgreSQL 当前已发布的全部 **3,428 条有效子块**（覆盖 3 个知识库、25 份教材）在 4 核 ARM64 CPU 上完成 100% 重新编码（耗时 `2435.67s`，吞吐 `1.41 chunks/s`），严禁混用 `BGE-M3` 与 `Qwen3` 向量。
  - 向量漂移审计（`reconcile_vectors`）：`drift_status = ok`，缺失、多余、跨租户与版本不一致均为 **0**。
  - 旧 BGE 集合曾为迁移保留。用户随后明确要求删除旧向量，已按用户要求删除，retired 配置已清空，不再提供依赖旧 BGE 集合的回滚。

## 三、原方案 vs 新方案五维实测对比

以下所有数据均在 `cpu1` 真实环境实测生成（原始记录保存在服务器 `/home/ubuntu/suwen-ai-app/releases/mineru-qwen3/benchmark-5dim.json`）。

### 维度 1 & 2：解析质量、每页解析耗时与内存峰值

| 页面类型 | 方案 | 路由层级 | 外部视觉 API 依赖 | 标题/表格/公式结构保留 | 关键词召回 | 每页耗时 (ms) | Worker RSS (MiB) | MinerU 容器峰值 RSS (MiB) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 普通文字页 | 原方案 (`pymupdf4llm`) | 全量解析 | 否 | 标题保留 | 4/5 (80.0%) | 597.85 | 425.06 | — |
| 普通文字页 | **新方案 (轻量原生路径)** | `lightweight` | **否 (0 模型调用)** | **标题保留 (`# / ##`)** | **4/5 (80.0%)** | **2.88** | **425.06** | **1880.23 (空闲常驻)** |
| 复杂表格页 | 原方案 (本地提取+混合页判定) | `mixed` 触发视觉 | **是（否则回退视觉）** | Markdown 表格 | 6/6 (100%) | 214.72 (未含远端视觉 RTT) | 425.68 | — |
| 复杂表格页 | **新方案 (`MinerU` Basic)** | `basic` | **否 (纯本地 CPU)** | **标题 + 标准 Markdown 表格** | **6/6 (100%)** | **2072.08** | **398.57** | **1880.23** |
| 数学公式页 | 原方案 (`pymupdf4llm`) | 原生文本层 | 否 | 无 LaTeX 公式块 (`$$` 缺失) | 6/6 (纯文本字符) | 204.15 | 398.57 | — |
| 数学公式页 | **新方案 (`MinerU` Basic)** | `basic` | **否 (纯本地 CPU)** | **标题 + `$$ ... $$` LaTeX 公式** | **4/6 (LaTeX 符号化)** | **6129.81** | **399.25** | **1987.34** |
| 扫描讲义页 | 原方案 (无外部视觉 API 时) | `scanned` | **强依赖外部视觉 API** | **本地提取 0 字符（失败）** | **0/6 (0.0%)** | 415.91 (仅检测) | 411.18 | — |
| 扫描讲义页 | **新方案 (`MinerU` Basic)** | `basic` | **否 (纯本地 CPU)** | **标题 + 正文 + `$$` 公式完整识别** | **4/6 (66.7%, 248 字)** | **4742.02** | **433.30** | **2100.93** |

> 说明：数学公式页与扫描页在 `MinerU` Basic 下会将公式转写为带空格的 LaTeX token（如 `R _ { n } ( x )`、`\mathrm{d}z / \mathrm{d}x`），精确无空格子串匹配计为 4/6，但实际数学公式结构与扫描中文正文均被保留了部分结构；关键词计数不足以证明数学等价或完整识别。历史 **2100.93 MiB** 来自进程名匹配后的 VmHWM 求和，不能称为指定容器的真实峰值。新版测量读取明确指定的 cgroup，并区分存活期峰值与每页采样。

### 维度 3：文档端到端入库总耗时（解析 + 父子分块 + Embedding + Milvus 建索引 + PG 发布）

| 测试文档 | 原方案 (`BGE-M3`) | 新方案 (`MinerU Basic + Qwen3-0.6B`) | 结果与分块说明 |
| --- | --- | --- | --- |
| 6 页纯文字讲义 PDF (6 个子块) | **14.12 s** (`pdf-native`) | **21.59 s** (`pdf-native`) | 普通文字页均走轻量路径（0 MinerU 调用）；`Qwen3-0.6B` (600M Decoder) 单块 CPU 编码略慢于 `BGE-M3` Encoder |
| 4 页综合复杂 PDF (文字+表格+公式+扫描) | **10.10 s** (`pdf-mixed`, stub 视觉仅产出 2 子块) | **20.69 s** (`pdf-mixed`, 真实本地 CPU OCR+表格+公式产出 4 父块/4 子块) | 新方案在无外部视觉 API 下真实完成扫描页/表格页/公式页本地 CPU 结构化提取与入库，约 **5.17 s/页** |

### 维度 4：检索 `Hit@K`、`MRR@8` 与精确引用证据命中率（同语料 3,428 子块配对评测）

| 评测集与检索路径 | 指标 | 原方案 (`bge-m3:latest`) | 新方案 (`qwen3-embedding:0.6b` + 官方 Query 指令) | 变化 |
| --- | --- | --- | --- | --- |
| **《动手学深度学习》15 题** · Dense-only | `Hit@1` / `Hit@3` / `Hit@8` | 14/15 / 14/15 / 14/15 (93.33%) | **15/15 / 15/15 / 15/15 (100.0%)** | **+6.67%（解决 `dl12` 漏召）** |
| **《动手学深度学习》15 题** · Dense-only | `MRR@8`（P50 延迟） | 0.9333（144.07 ms） | **1.0000**（195.20 ms） | **+0.0667（满分 1.0）** |
| **《动手学深度学习》15 题** · Hybrid (Dense+BM25+RRF) | `Hit@1` / `Hit@3` / `Hit@8` | 14/15 / 14/15 / 14/15 (93.33%) | **14/15 / 15/15 / 15/15 (100.0%)** | **`Hit@3` & `Hit@8` 达 100%** |
| **《动手学深度学习》15 题** · Hybrid (Dense+BM25+RRF) | `MRR@8`（P50 / P95 延迟） | 0.9333（147.74 / 182.94 ms） | **0.9667**（198.06 / 225.75 ms） | **+0.0334** |
| **《高等数学》29 题** · Dense-only | 章节 `Hit@1` / `Hit@8` / `MRR@8` | 26/29 / 28/29 / 0.9253 | **28/29 / 29/29 (100%) / 0.9724** | **`MRR@8` +0.0471** |
| **《高等数学》29 题** · Hybrid RRF | 章节 `Hit@1` / `Hit@3` / `MRR@8` | 26/29 / 28/29 / 0.9368 | **27/29 / 29/29 (100%) / 0.9655** | **`Hit@3` 达 100%，`MRR` +0.0287** |
| **《高等数学》14 题精确引文提示** · Hybrid RRF | 精确引用证据 `Hit@1` / `Hit@3` / `MRR@8` | 12/14 (85.71%) / 13/14 (92.86%) / 0.9048 | **13/14 (92.86%) / 14/14 (100%) / 0.9643** | **精确证据 `Hit@3` 达 100%，`MRR` +0.0595** |

### 维度 5：后台持续入库期间的在线检索、在线聊天（SSE）延迟与引用准确性

测试方法：在后台循环执行 4 页综合复杂 PDF 完整入库任务的同时，前台并发发起 10 次真实混合检索与 3 轮破坏缓存的真实 `/api/chat` 流式问答（2 题教材问答核验 `/api/kb/{kb_id}/chunks/{id}/context` 原文引用章节一致性 + 1 题超纲拒答零伪造引用核验）。

| 场景 | 方案 | 检索 P50 / P95 (ms) | 在线聊天首字 TTFT P50 / P95 (ms) | 在线聊天总耗时 P50 / P95 (ms) | 历史来源可解析/章节匹配/拒答代理检查 |
| --- | --- | --- | --- | --- | --- |
| 空闲基线 (Idle) | 原方案 (`BGE-M3`) | 141.24 / 1320.83 | 7970.27 / 9287.85 | 8657.12 / 10222.42 | **3/3 (100%)** |
| 后台入库并发期间 | 原方案 (`BGE-M3`) | 141.99 / 650.66 | 8989.15 / 14044.10 | 11358.80 / 15237.22 | **3/3 (100%)** |
| 空闲基线 (Idle) | **新方案 (`MinerU + Qwen3-0.6B`)** | **191.59 / 1055.38** | **6981.48 / 7351.75** | **7976.99 / 8175.85（成功配对样本 n=2）** | **2/3 来源/拒答代理检查通过；1 次 HARNESS_PROTOCOL_ERROR，归因未验证** |
| 后台入库并发期间 | **新方案 (`MinerU + Qwen3-0.6B`)** | **1967.38 / 2261.28** | **13704.68 / 15843.56** | **14607.56 / 16650.79（成功配对样本 n=2）** | **2/3 来源/拒答代理检查通过；1 次 HARNESS_PROTOCOL_ERROR，归因未验证** |

> 实测存在明确代价：旧方案后台复杂页使用 stub 视觉，占用本地 CPU 的工作量与新方案不同。新方案后台检索 P50 为 1967.38 ms；空闲和后台各 3 次聊天中各有 1 次协议失败。成功响应的章节匹配不能等同于引用原文支持答案。TTFT 与总耗时现在采用同一组成功且有完整计时的样本；失败总耗时另列，协议错误来源尚未查明。

## 四、当前结论与清理策略

部分章节 Hit@K / MRR 指标提高，后台在线检索与入库耗时也明显增加，不能称为所有指标全面优于旧方案。真实答案支持准确率缺少原文及最终回答标注，记为未测量。历史内存数字仅作进程采样参考。

当前默认模型继续使用 Qwen3-Embedding-0.6B。旧向量已经删除，BGE 模型及旧向量集合不再用于运行或回滚。当前 PG、教材、Qwen 集合及独立 Dense 答案缓存保留；旧集合删除没有创建备份。

新版评测及离线复核源码已纳入 Git：`eval/run_mineru_embedding_benchmark.py` 和 `eval/benchmark_reporting.py`。默认入口只处理已有 JSON，不发起聊天或模型请求。历史旧模型基线因权重及向量清理不能原地重跑，其数字保留为历史证据。新测量必须注明输入、样本数、失败率及测量范围。

## 五、审查修复与旧向量清理实录

日期：2026-12-15（Asia/Shanghai）。原实现：`9c1f5bcc823a9a839934ea7165232037461148a6`。
本次用户明确授权删除旧向量并修复审查问题。默认模型继续为 Qwen3-Embedding-0.6B；
不部署本地 Chat、不设置容器内存或 CPU 硬上限、不修改 Harness 主体、正式计划或学情架构。

### 修复状态

| 问题 | 实际修改 |
| --- | --- |
| 模型与集合不匹配 | Settings 拒绝冲突的模型设置和其他模型的集合后缀；Milvus 的创建、探测及向量读写再次校验，覆盖 model_copy。元数据扫描和合法删除仍可用于清理旧集合 |
| 自动推导旧集合 | Milvus retired 配置为空时返回 None，不再按后缀自动恢复旧索引 |
| ID 续跑误复用旧向量 | 迁移日志记录安装模型 digest、源快照、输入/元数据/float32 向量哈希；只有完整匹配才复用，其余重编码；缺日志或模型/语料变更拒绝续跑 |
| 迁移期间写入遗漏 | 复用已有停写容器/PID 检查，批次前及完成前复核；源数据和模型身份结束时再次校验；当前/retired 集合不能成为迁移目的地 |
| 取消留下解析子进程 | 创建失败、超时、取消均回收临时输入；独立进程组先 SIGTERM 再必要时 SIGKILL，并等待退出；子进程把 TERM 转为异步取消以通知 MinerU |
| 远程解析未取消 | MinerU 客户端在取消、超时或 I/O 失败时发出公开 cancel 请求，失败记录错误类型；固定版本没有公开删除结果接口，不承诺即时删除服务端历史文件 |
| 解析日志污染原文 | 原文输出使用独立文件描述符，Python/native stdout 诊断进入 stderr；父进程有界收集输出，日志只记录退出码及字节数 |
| TypeError 重复请求 | 编码兼容层先检查方法签名，不再捕获方法内部 TypeError 后重发请求 |
| 评测口径 | 失败单列；TTFT/总耗时使用相同成功样本；来源/章节/拒答代理与原文支持标注分开；缺标注时支持准确率为 None |
| 内存测量和复现 | 新测量读取明确指定容器的 cgroup，峰值标注为存活期峰值；历史进程名求和不作为容器峰值；历史评测源码和离线校验器纳入 Git，默认不调用模型 |
| 部署依赖漂移 | backend-constraints.txt 记录当前运行的 115 个依赖版本，新构建保持该版本集 |

迁移日志只保存哈希与进度，不保存教材原文或 Dense 数组。操作员必须保持全部写入者停止，
直到迁移验证和配置切换完成；独立数据库副本才允许 offline-source。日志不能代替停写控制。

### 已执行验证

- 本地完整单元测试：`python -m pytest -q -p no:cacheprovider tests/unit`，1171 passed、25 skipped。
  跳过包含未选择真实 Milvus 的测试和原有可选运行时条件；没有把跳过算为通过。
- 后续修改的定向验证：29 passed，包含真实解析子进程退出与原文/诊断分离。
- Ruff 检查通过；文档检查在最终交付前再次执行。
- 真实 PostgreSQL/Milvus 首轮执行到业务测试：3 passed，旧集合清理测试因测试查询未设置 limit 失败。
  查询已修正；旧集合删除保护、Memory 异步、PDF 入库与原生 Milvus 回归共 26 passed，0 skipped。
- 集成测试使用专用临时 PG 数据库、Redis 容器与 UUID 命名的 Milvus 集合。Embedding 使用受控编码器，
  BM25 Function、索引、数据扫描及过滤由真实 Milvus 执行；不据此宣称模型检索质量提高。

### 历史评测修正

原始输入仍为 Gemini 在 cpu1 保存的 benchmark-5dim.json。本次仅做离线复核，没有重新调用付费聊天模型。

| 场景 | 成功/尝试 | 成功配对 TTFT P50/P95 ms | 同组总耗时 P50/P95 ms |
| --- | --- | --- | --- |
| 旧方案空闲 | 3/3 | 7970.27 / 9287.85 | 8657.12 / 10222.42 |
| 旧方案后台 | 3/3 | 8989.15 / 14044.10 | 11358.80 / 15237.22 |
| 新方案空闲 | 2/3 | 6981.48 / 7351.75 | 7976.99 / 8175.85 |
| 新方案后台 | 2/3 | 13704.68 / 15843.56 | 14607.56 / 16650.79 |

新方案空闲及后台各有一次 HARNESS_PROTOCOL_ERROR，归因尚未验证。原文支持标注数为 0，
真实答案支持准确率未测量；历史章节/来源/拒答代理检查结果不作为它的替代。
旧方案复杂页采用 stub 视觉，新方案执行 CPU OCR，负载不相等。后台检索 P50 142→1967 ms 的
历史代价仍存在，不能宣称已通过这些正确性修复消除 CPU/Embedding 队列竞争。

历史 2100.93 MiB 是全机进程名匹配后的 VmHWM 和；指定容器的真实峰值没有在历史运行中测量。
新版 cgroup 读数必须提供准确路径，缺挂载返回未测量，不再以其他进程替代。

### 清理与部署

旧向量清理及当前集合保护验证完成。已删除 BGE 教材集合 3428 点和 BGE 答案缓存 4 点；当前 Qwen 3428 点与答案缓存 2 点的完整指纹前后一致。操作使用
scripts/delete_retired_milvus_vectors.py，只删除显式指定的旧集合，拒绝当前集合、当前答案缓存及其别名。
停写前后读取当前集合的全部 ID、scope、payload 与 float32 Dense 指纹；没有创建旧数据备份。

当前 Qwen 教材集合及 Dense-only 答案缓存、PG 教材与用户资料保留。最终集合数量、数据条数、
部署健康检查记录于同目录的私有服务器收据；本次代码提交在测试与旧集合清理后生成，运行环境继续保持单用户。

实际清理命令在停写期间执行：

```bash
python -m scripts.delete_retired_milvus_vectors \
  --collection eduagents_chunks_bm25_v2_ollama_bge_m3_v1 \
  --collection eduagents_chunks_bm25_v2_ollama_bge_m3_v1_answers \
  --confirm-current-collection eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1 \
  --writer-container suwen-ai-app-api-1 --writer-container suwen-ai-app-worker-1 \
  --receipt /records/retired-vector-cleanup.json
```

本次没有重跑完整教材相关性评测或真实付费聊天，不声称修复后性能提高。当前 PostgreSQL Schema 仍为 0051，无新的 Schema 迁移。

### 最终部署与真实检索检查

修复源码提交及服务器 API/Worker 的 `CODE_VERSION`：
`0761a9aedb1d261dd472d261cfc7efd906301bd8`，已推送 `origin/course-learning`。
API/Worker 镜像为 `suwen-ai-backend:0761a9a`；后续报告提交不改变业务源码或镜像。
活动源码目录为 `/home/ubuntu/suwen-ai-app/current`，指向本次 repair release。

最终 `/api/health/ready` 为 `ok`；PostgreSQL、Redis、Milvus、Worker 和向量审计均正常。
漂移、缺失、多余、错误租户、文档不一致及审计错误均为 0。当前仅一个用户，保留
3 个知识库、25 份文档、5055 个父子块、1 个正式计划及 14 个 Harness 会话。
全部苏问运行容器 `Memory=0`、`NanoCpus=0`；Ollama 仅有 `qwen3-embedding:0.6b`。

真实检索直接在新部署 API 容器中调用同一 `RetrievalService`、Qwen Embedder、MilvusStore
及 PostgreSQL `validate_vector_candidates`。每库选取一个已发布子块的标题或正文片段作为
连通性查询，关闭 Rerank 与 local evidence，未调用 Chat 或付费模型。

| 知识库 | Dense-only | BM25-only | RRF | 错误租户 / 未授权查看者 / 错误知识库 |
| --- | --- | --- | --- | --- |
| AI Agent 应用开发 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 全部返回空 |
| 深度学习 · 动手学深度学习 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 全部返回空 |
| 高等数学讲义 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 返回 3 条，权限合法 | 全部返回空 |

共 9 次正常路径和 9 次权限负例通过，检索错误为 0。单次耗时仅记录于私有收据，
不是 P50/P95 或质量评测。首轮临时 smoke 脚本在断言处退出，未生成成功收据，不计通过；
后续检查显式使用 `tenant_session` 读取 RLS 保护的知识库，并逐路记录结果及失败状态。

服务器操作收据位于 `/home/ubuntu/suwen-ai-app/current` 所指源码目录的父目录：
`retired-vector-cleanup.json`、`deployment-verification.json`、`native-tests.log`、
`live-retrieval-verification.json`。收据不包含数据库凭据或教材原文。

真实 PG/Milvus 测试的最终 pytest 参数为：

```bash
INTEGRATION=1 EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 \
python -m pytest -q -p no:cacheprovider -o asyncio_mode=auto \
  tests/integration/test_embedding_reencode.py::test_real_retired_deletion_preserves_current_data_and_protects_alias \
  tests/integration/test_memory_async.py \
  tests/integration/test_pdf_recognition_ingestion.py \
  tests/unit/test_milvus_store.py
```

此命令在一次性测试容器中执行，PG/Redis 由测试 fixture 建立独立资源，Milvus 使用
UUID 命名集合。结果为 **26 passed、0 skipped、18 warnings，120.96 秒**。
此前前三项重编码集成测试为 3 passed；首轮缺失 asyncio 配置产生的 4 个 setup error、
随后一次清理测试查询缺少 limit 的失败均已记录并修正，没有把失败运行算作通过。

### 本次真实调用链与源码定位

| 入口及用途 | 当前源码与关键函数 |
| --- | --- |
| 教材检索 | `main.lifespan` → `RetrievalService.retrieve` → `embed_queries_compat` / `MilvusStore.search_sparse` → RRF → PG 当前版本与权限复核；Qwen Query 带检索指令，BM25 接收原始 Query |
| 模型空间校验 | [config.py](../../packages/core/src/eduagents_core/config.py#L485) 的 `validate_embedding_collection`、`configure_models`；[milvus_store.py](../../packages/core/src/eduagents_core/vectorstore/milvus_store.py#L92) 的 `_ensure_ready`、`_row`、`_search` |
| 重新编码 | [reencode_milvus_embeddings.py](../../scripts/reencode_milvus_embeddings.py#L166) 的 `reencode` → 停写检查 → 已发布 PG 子块 → 模型 digest 与可信日志核验 → Document Embedding → 版本化目标集合 → 全量复核；本次没有再次全量编码 |
| 旧向量删除 | [delete_retired_milvus_vectors.py](../../scripts/delete_retired_milvus_vectors.py#L24) 的 `delete_retired` → 显式名称和别名保护 → 停写检查 → 当前集合指纹 → 删除旧集合 → 当前指纹复核 |
| 聊天附件 | [chat_attachments.py](../../apps/api/src/eduagents_api/routers/chat_attachments.py#L211) 的 `extract_attachment_document` → 独立进程 → `recognize_pdf` → MinerU；取消/超时触发进程组退出和临时输入清理 |
| 远程取消 | [mineru_client.py](../../packages/core/src/eduagents_core/document_recognition/mineru_client.py#L255) 的 `parse_pdf_via_mineru_api` → 公开任务 API → 超时/取消时公开 cancel API |
| 编码兼容 | [providers.py](../../packages/core/src/eduagents_core/embedding/providers.py#L73) 的 `embed_queries_compat` 在调用前检查签名，方法内部 TypeError 原样传播 |
| 历史评测复核 | [benchmark_reporting.py](../../eval/benchmark_reporting.py#L30) 的 `summarize_chat`、`correct_record` 和 [run_mineru_embedding_benchmark.py](../../eval/run_mineru_embedding_benchmark.py) 的默认离线入口 |

未解决的边界：没有重新验证付费聊天的 HARNESS_PROTOCOL_ERROR 归因与答案支持度；
没有重新测量完整教材质量或后台并发性能；固定 MinerU 公共 API 无结果删除接口，
远程取消不等于删除历史解析结果。旧 BGE 权重及集合已删除且没有备份，不存在旧向量回滚；
若将来切换模型，必须建立新版本集合并重新编码。本次未替换 Ollama。

## 六、同一用户新增 AI Agent 教材后的真实试用

2026-12-15（Asia/Shanghai）。用户选择优先补充“AI Agent 应用开发”，沿用服务器唯一用户，
没有新建账号、删除原教材、修改业务源码或调用付费模型。

通过正式 `POST /api/kb/{kb_id}/documents?enrichment=headings` 上传 7 份 Markdown，
ARQ 使用已有结构化解析、父子分块、Qwen Document Embedding、Milvus 原生 BM25 与版本发布链路。
其中 6 份来自 Harness `dsh-v0.2.2-rc.2` 的官方中文资料，固定上游 Commit
`ddac96760b6edf8fa0fe17cbdcf0b512f4c12b2c`，与项目 SDK `0.2.2rc2` 对应：Python SDK、工具、
会话、Conversation 组装、Compaction、Agent 生命周期；另一份为当前项目工程架构说明。
新增原文件合计 203539 字节，源地址及 SHA256 保存在私有 `sources.json`。

| 实际数据 | 上传前 | 上传后 |
| --- | --- | --- |
| 当前用户全部文档 | 25 | 32 |
| AI Agent 课程文档 | 4 | 11，全部 ready / published_version=1 |
| AI Agent 课程有效子块 | 16 | 354 |
| PG 全部父子块 | 5055 | 5510 |
| Milvus 实际教材点数 | 3428 | 3766 |
| AI Agent kb_version | 1 | 8 |

Milvus 点数来自完整 ID/Scope/Payload/Dense 扫描，与 PG 当前已发布子块 ID 集合完全相等。
`get_collection_stats` 在本次观察时仍返回 3428，不能拿延迟更新的统计条数判断新增向量丢失。
原有 3428 点完整指纹仍为 `f4e29950218d8b5efdb9f176fc38b15f6872e43dc1e152da00dd367ead9b4dbb`，
没有重新编码旧教材；独立答案缓存 2 点的指纹也未改变。实际向量审计和就绪检查均为 ok，
缺失、多余、错误租户及文档不一致均为 0。用户仍为 1 个，正式计划 1 个，Harness 会话 14 个，
LearnerInsight 0 条。

### 试用条件与检索结果

选取 8 个原有资料问题、14 个新增 API/机制细节问题。每题标注一个指定文档和一段能够支持
关键事实的原文。上传前后使用同一组 22 题、同一 Qwen 模型、candidate_k=64、final_k=8，
关闭 Rerank 与 local evidence，分别执行 Dense-only、BM25-only、RRF。每条路径重复三轮，
轮换路径顺序；每路径先执行一次不计时预热。每阶段 198 次检索，每路径延迟样本 n=66；
质量结果只取第一轮的 22 个不同问题，不将重复执行当成额外评测题。

| 路径 | 原有8题指定原文 Hit@8 前→后 | 新增14题指定原文 Hit@8 前→后 | 原有题 MRR@8 前→后 | 新增题 MRR@8 后 | P50/P95 ms 前→后 |
| --- | --- | --- | --- | --- | --- |
| Dense-only | 8/8 → 8/8 | 0/14 → 14/14 | 0.8750 → 0.7750 | 0.7585 | 182.54/212.55 → 188.76/218.23 |
| BM25-only | 8/8 → 8/8 | 0/14 → 13/14 | 0.8542 → 0.8542 | 0.8089 | 18.77/21.02 → 24.42/26.20 |
| RRF | 8/8 → 8/8 | 0/14 → 14/14 | 0.9375 → 0.9375 | 0.7917 | 192.44/227.26 → 208.34/242.01 |

全部 396 次检索无请求/路由错误，无返回范围错误。上传后另有 3 项错误租户、未授权查看者、
错误知识库负例通过。真实 HTTP 检索调试接口 3 次为 200，各打开前两个引用，共 6 次均为 200；
对已发布 SDK 文档再次上传，返回原 Document ID 和原 version，未产生重复文档。

新题上传前的 0/14 表示指定新资料尚未存在，不等于旧系统一定无法回答这些问题。
此处的 Hit/MRR 是指定文档中已标注原文的命中指标，没有完整相关 Chunk 标注，不计算
Recall/nDCG，也不能当作最终模型回答准确率。共有多份资料可能支持同一答案，旧指定原文
排序后移不必然表示最终答案质量下降。本次没有生成付费聊天回答。

### 实际失败与排序变化

- `new04`：“工具取消是否能硬终止同一个进程里的工具代码？” 指定英文原文为
  `cannot hard-kill same-process code`。BM25 将指定原文排在稀疏候选第 34，指定文档首次排第 9，
  超出 Top-8；Dense 原文排第 7，RRF 融合后排第 3。中文提问与英文 JSDoc 的词项差异是本例
  需要继续评测的因素，不能据此断言所有中文技术问题都需要同一种处理。
- `old01` 的原“同一个调用 ID”证据在 Dense 中由第 1 后移至第 5，Dense 原有题 MRR 下降；
  RRF 原有题 MRR 保持 0.9375。新增资料扩大覆盖，也会增加相似候选的竞争。
- RRF P50 在本轮观察中由 192.44 增至 208.34 ms。服务器为同一 4 核 ARM64 CPU、无 GPU，
  仍运行其他服务；这是预热和重复查询条件下的观察值，不是隔离负载下的因果性能结论。

数据库各新增文档 created_at 至最后 updated_at 的批次跨度为 192.88 秒，包含排队、解析、
Embedding 与发布，不是纯 Embedding 时间。上传控制会话期间发生中断，ARQ 继续完成全部
7 份入库；完整后台查询与 CPU 收据未收集到，不报告后台 P50/P95 或入库期间 CPU 峰值。

### 数据库客户端为空的排查实录

应用数据库为 `eduagents`，角色 `edu_app`。未设置 `app.tenant_id` 时，documents、chunks、
knowledge_bases、plans 均返回 0；在现有用户的事务上下文中分别返回 32、5510、3、1。
截图打开的 `assessment_submissions` 是作答提交表，授权查询下也为 0，上传教材不会写入它。
查看教材应打开 documents/chunks。数据库 GUI 的多个编辑器可能使用不同连接，事务级设置
只对当前事务有效；在连接初始化查询中设置当前用户上下文并重连，可用于本用户的表格查看。
没有关闭 RLS、增加 BYPASSRLS 权限或调整业务权限。

私有原始记录与可复现操作脚本：
`/home/shunw/.local/share/eduagents-migration/20261215-doc-growth/` 中的
`run_growth.py`、`verify.py`、`summarize.py`、`cases.json`、`sources.json`、
`baseline.json`、`after.json`、`verification.json` 和 `comparison.json`。
服务器保留 baseline/after/verification 收据于当前 release 的父目录
`document-growth-20261215/`。上传前 baseline 无法在已经扩容的当前 Collection 原样重跑；
报告保留原始测量结果，不为复现实验删除当前用户教材。

## 七、同一用户补充线性代数与概率论讲义后的真实试用

2026-12-15（Asia/Shanghai）。按用户追加要求，将项目已有的 `corpus/linear_algebra.md` 和
`corpus/probability.md` 上传到原“高等数学讲义”，保留同一个用户与课程 ID、原微积分教材和
前次 AI Agent 课程资料。两份文件分别为 50491 / 50819 字节，合计 101310 字节，属于项目
现有讲义与回归语料，不作为独立真实教学效果标注。实际链路仍为正式上传 API 的
`enrichment=headings` → ARQ → Markdown 解析 → 父子分块 → Qwen Embedding → Milvus 原生
BM25/Dense → PG 版本发布；没有修改业务代码、调用付费模型或重启服务。

| 实际数据 | 上传前 | 上传后 |
| --- | --- | --- |
| 当前用户全部文档 | 32 | 34 |
| 高等数学课程文档 | 1 | 3，全部 ready / version=published_version=1 |
| 高等数学课程有效子块 | 38 | 186 |
| PG 全部父子块 | 5510 | 5717 |
| Milvus 实际教材点数 | 3766 | 3914 |
| 高等数学 kb_version | 1 | 3 |

新增 148 条向量。上传前后的原有 3766 点完整指纹相同，SHA256 为
`35e73beb6f646c39616d92e457a3e7da6db989af5dc31a85535ee9395e1e8cc7`，没有重新编码旧资料。
全部 3914 个向量 ID 与 PG 当前已发布有效子块 ID 完全相等；独立 Dense 答案缓存仍为
2 条且指纹不变。Milvus 统计接口在本轮观察时仍报告 3766，实际条数采用完整扫描结果。
向量漂移审计和就绪检查均为 ok，缺失、多余、错误租户及文档不一致均为 0。
用户仍为 1 个，正式计划 1 个，Harness 会话 14 个，LearnerInsight 与作答提交均为 0。

### 评测条件与结果

使用现有 `eval/golden_set/v2.jsonl` 的全部 60 题：29 道微积分、25 道线性代数/概率论、
6 道声明资料中无答案的题。golden 文件 SHA256 为
`88bdcf2b9b424699f625cd14d2fc0bd844fe9cd5a4c8a64c88e731142f9e9fa6`。
先保存上传前结果，再上传并等待全部发布，随后使用相同题目重新执行。

每阶段分别执行 Dense-only、BM25-only、RRF，各重复三轮，轮换路径顺序；每路径一条
不计时预热请求，candidate_k=64、final_k=8，关闭 Rerank 与 local evidence，使用同一
Qwen3-Embedding-0.6B 与官方 Query 指令。单次只有一个在途检索请求，RRF 内部保留两路
受控并发。每阶段 540 次、前后共 1080 次检索，每路径每阶段延迟样本 n=180；质量指标
只取第一轮不同题目，重复轮次不当作额外题目。

| 路径 | 原有29题章节 Hit@8 前→后 | 原有章节 MRR@8 前→后 | 新增25题章节 Hit@3 前→后 | 新增章节 MRR@8 后 | P50/P95 ms 前→后 |
| --- | --- | --- | --- | --- | --- |
| Dense-only | 29/29 → 29/29 | 0.9724 → 0.9724 | 0/25 → 25/25 | 0.9600 | 182.00/251.55 → 183.88/274.48 |
| BM25-only | 29/29 → 29/29 | 0.8994 → 0.8879 | 0/25 → 25/25 | 0.9600 | 22.54/25.18 → 25.79/28.75 |
| RRF | 29/29 → 29/29 | 0.9655 → 0.9655 | 0/25 → 25/25 | 0.9800 | 197.08/267.08 → 206.44/289.95 |

golden 中 14 道原有题与 25 道新增题还提供了原文提示。按指定教材/章节内的提示命中计算：

| 路径 | 原有14题提示 Hit@3 前→后 | 原有提示 MRR@8 前→后 | 新增25题提示 Hit@3 后 | 新增提示 MRR@8 后 |
| --- | --- | --- | --- | --- |
| Dense-only | 13/14 → 13/14 | 0.9429 → 0.9429 | 25/25 | 0.8400 |
| BM25-only | 14/14 → 13/14 | 0.9286 → 0.9048 | 25/25 | 0.9067 |
| RRF | 14/14 → 14/14 | 0.9643 → 0.9643 | 25/25 | 0.8933 |

全部 1080 次检索无请求/路由错误，无返回范围错误。上传后另有 3 项错误租户、未授权
查看者、错误知识库负例通过。真实 HTTP 检索接口 3 次为 200，各打开前两个引用，共
6 次均为 200。Neumann 级数命中线性代数 4.4 节，0.975 正态分位数命中概率论 2.4 节，
原牛顿-莱布尼茨问题仍能打开微积分 5.4 节。另在 AI Agent 与深度学习两个现有课程执行
检索，不返回数学课程 Chunk；用这些课程 URL 打开已知数学 Chunk，均返回 404。
再次上传同一讲义返回原 Document ID 和 version，没有重复创建或重建。

章节命中只是已有 golden 的教材/章节代理指标，提示命中只说明标注的原文片段进入候选，
不能证明整道题的所有必要证据已覆盖。未提供完整独立 Chunk qrels，不计算 Recall/nDCG。
6 道无答案题保留各阶段候选，不把空的指定来源标签算作实际拒答成功；本次没有生成付费
模型回答，不报告最终答案准确率或端到端拒答率。新增题上传前 0/25 表示指定新教材不存在，
不能由此断言旧系统无法根据其他资料回答。

### 排序回退与后台负载代价

- `q27`：“微积分基本定理指的是哪条结论？” BM25 将指定微积分章节及原文提示由第 2
  后移至第 6；前两条变为概率论的 delta 方法、密度与分布函数导数关系。相关概念在新增
  教材中再次出现，使正确指定来源退出 Top-3，但仍在 Top-8。RRF 此题排序保持原结果。
- `q40`：“矩阵序列收敛的 ε-N 定义是什么？” RRF 首条为微积分的数列极限，指定线性
  代数章节排第 2；Dense 第 2，BM25 第 1。新题整体章节 MRR 为 0.98，不是全部 Top-1 命中。
- 各路径的观察延迟均有增加；本次没有调参去消除失败样本或宣称文档越多效果越好。

后台入库期间设定至少 10 秒的查询间隔，顺序执行原有问题的 RRF 检索，轮换前 8 题，共 14 次，
无请求/路由错误及范围错误。下表空闲样本与后台样本按同一问题及重复轮次匹配，n 均为 14：

| 条件 | 检索 P50/P95 ms |
| --- | --- |
| 上传前同题空闲 | 200.74 / 269.54 |
| 两份讲义后台入库期间 | 3104.11 / 4501.99 |
| 上传后同题空闲 | 194.56 / 233.00 |

入库从全部上传完成至检测全部 ready 为 172.01 秒，5 秒轮询存在检测间隔；数据库
created_at 至最后 updated_at 的批次跨度为 166.96 秒，包含排队、解析、Embedding 和发布，
均不是纯模型推理时间。服务器仍为 4 核 ARM64、约 24 GiB、无 GPU，容器无 CPU/内存
硬配额。入库期间按 `/proc/stat` 每 2 秒采样整机 CPU，共 86 个样本：P50 99.88%、
P95 100%、最大 100%。这些读数含同机其他服务，不是某一个容器的 CPU 指标。
允许满载能够完成本轮入库，但在线检索明显变慢；这组小样本不能当成部署吞吐能力或
未来所有教材负载的稳定 P95。

原始记录、源文件及可复现脚本位于
`/home/shunw/.local/share/eduagents-migration/20261215-math-growth/`。实际命令为：

```bash
python run_trial.py baseline
python run_trial.py upload
python run_trial.py after
python verify.py
python summarize.py
```

脚本通过既有 SSH 别名 cpu1 在真实 API 容器中执行，未向输出暴露访问 Token 或数据库
凭据。服务器当前 release 父目录 `math-growth-20261215/` 保留阶段收据；上传前基线已经
完成，扩容后的当前 Collection 无法直接重跑原基线，不为复现删除用户现有资料。
本次报告变更完成后执行 `make docs-check`、`git diff --check`，不重复运行无代码变化的全量单元测试。
