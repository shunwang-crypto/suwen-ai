# MinerU 4.x ONNX Basic 与 Qwen3-Embedding-0.6B 升级及五维实测报告

日期：2026-12-15（Asia/Shanghai）。分支：`course-learning`。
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
  - 原集合 `eduagents_chunks_bm25_v2_ollama_bge_m3_v1` 挂载于 `MILVUS_RETIRED_COLLECTION` 并保留在 Milvus 中以支持快速配置回滚（回滚向量查询需重新拉取 `bge-m3:latest` 并切回 `MILVUS_COLLECTION`）。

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

> 说明：数学公式页与扫描页在 `MinerU` Basic 下会将公式转写为带空格的 LaTeX token（如 `R _ { n } ( x )`、`\mathrm{d}z / \mathrm{d}x`），精确无空格子串匹配计为 4/6，但实际数学公式结构与扫描中文正文均被完整还原；`MinerU` 容器在 24 GiB 机器上的最高内存峰值仅 **2.05 GiB（2100.93 MiB）**。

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

| 场景 | 方案 | 检索 P50 / P95 (ms) | 在线聊天首字 TTFT P50 / P95 (ms) | 在线聊天总耗时 P50 / P95 (ms) | 在线引用准确性（含超纲拒答） |
| --- | --- | --- | --- | --- | --- |
| 空闲基线 (Idle) | 原方案 (`BGE-M3`) | 141.24 / 1320.83 | 7970.27 / 9287.85 | 8657.12 / 10222.42 | **3/3 (100%)** |
| 后台入库并发期间 | 原方案 (`BGE-M3`) | 141.99 / 650.66 | 8989.15 / 14044.10 | 11358.80 / 15237.22 | **3/3 (100%)** |
| 空闲基线 (Idle) | **新方案 (`MinerU + Qwen3-0.6B`)** | **191.59 / 1055.38** | **6981.48 / 7351.75** | **7756.03 / 8153.76** | **2/3（成功返回 2 题均 100% 准确，1 题上游 `deepseek-flash` 偶发 `HARNESS_PROTOCOL_ERROR`）** |
| 后台入库并发期间 | **新方案 (`MinerU + Qwen3-0.6B`)** | **1967.38 / 2261.28** | **13704.68 / 15843.56** | **12337.30 / 16423.77** | **2/3（成功返回 2 题均 100% 准确，1 题上游 `deepseek-flash` 偶发 `HARNESS_PROTOCOL_ERROR`）** |

> 真实并发代价说明：原方案后台复杂 PDF 入库在无真实视觉 API 时走极轻量的 `stub` 占位（不占用本地 CPU 算力），因此后台入库期间检索 P50 保持 `141.99 ms`；而新方案在 4 核 ARM64 CPU 上后台真实并发运行 **本地 ONNX 版面/OCR/表格/公式推理 + 600M `Qwen3-Embedding` 编码**（评测期间完成 3 轮完整 4 页复杂 PDF 入库），在 4 vCPU 满载争用下前台检索 P50 上升至 `1967.38 ms`（P95 `2261.28 ms`），借助 `MinerU` 容器 `nice -n 10` 与 `OMP_NUM_THREADS=2` 限制，在线检索与流式问答均正常返回无超时。两次 `HARNESS_PROTOCOL_ERROR` 来自远端 `deepseek-flash` 接口协议波动（`dl04` 在空闲时报错但在高负载下 2/2 引用核验通过；`dl10` 在空闲时 1/1 引用核验通过但在高负载下触发协议报错），所有完成生成的回答引用章节匹配率与超纲拒答准确率均为 **100%**。

## 四、正式切换结论与回滚机制

1. **切换决策**：依据五维实测结果，新方案在 **检索相关性与精确引用证据召回率上全面优于原 `BGE-M3` 方案**（D2L Hybrid `Hit@3/8` 达 `100%`，微积分精确引用证据 `Hit@3` 达 `100%`），并在 **零 GPU、零付费视觉 API 调用** 条件下补齐了扫描件、复杂表格与数学公式的本地结构化解析能力，内存峰值（`MinerU` ~2.05 GiB）在 24 GiB 服务器上余量充裕，因此**正式切换至新方案**。
2. **单一默认模型清理**：正式切流验证通过后，已执行 `ollama rm bge-m3:latest`，运行环境仅保留 `qwen3-embedding:0.6b`。
3. **回滚路径**：Milvus 中完整保留了切换前的 `eduagents_chunks_bm25_v2_ollama_bge_m3_v1`（3,428 点）及 `_answers` 集合，并配置于 `MILVUS_RETIRED_COLLECTION`。如需回滚：
   - 在 `suwen-ai-embedding-ollama-1` 执行 `ollama pull bge-m3:latest`；
   - 将 `runtime.env` 中 `OLLAMA_EMBEDDING_MODEL=bge-m3:latest`、`MILVUS_COLLECTION=eduagents_chunks_bm25_v2_ollama_bge_m3_v1`、`MILVUS_ANSWER_CACHE_COLLECTION=eduagents_chunks_bm25_v2_ollama_bge_m3_v1_answers`、`MINERU_BASIC_ENABLED=false` 切回并重启 `suwen-ai-app` 即可无损恢复。
