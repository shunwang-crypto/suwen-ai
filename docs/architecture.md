# 系统架构与产品边界

> 状态：Active
> 目标读者：产品、开发和测试
> 最终事实：当前代码、Alembic migration 和自动化测试。

## 产品定位

苏问 AI课堂是以学生长期状态为中心的学习平台。知识库负责可信资料，AI 工作流负责问答、
练习、计划和辅导，真实作答与错题为学习状态提供证据，FSRS 与掌握度模型决定后续复习、
画像和建议。

系统不是通用聊天壳，也不是已经完成的教务系统。当前主产品角色是学生；教师和管理员
已有受限专项界面，但班级任务、教师批量阅卷和成绩管理仍未形成完整闭环。

## 角色与权限

### 学生

拥有个人知识库、对话、测验、题目资料、真实作答、错题、复习、计划、画像、报告、偏好
和账户数据。个人资源通过用户/租户条件和 PostgreSQL RLS 隔离。

### 教师

当前教师接口用于列出和导出本人可访问的普通测验。导入错题产生的历史隐藏 Quiz 和题目
资料中的 `Question` 不会混入教师组卷列表。班级、任务下发、批量阅卷和成绩管理是后续
产品阶段。

### 管理员与机构管理员

平台管理员通过 `/admin`、`/evals` 及受保护 API 查看运营、成本、延迟、评估、故障注入、
反馈和账户状态。机构管理员管理机构成员与共享知识库。

平台角色 `admin` 与机构成员角色 `admin/member` 是两套不同权限，不能混用。

## 核心概念

### 知识库（KnowledgeBase）

知识库保存教材、讲义、笔记和网页等参考内容。`Document` 经 Worker 解析为 `Chunk`，再写入
向量库；问答、引用定位、学习指南和知识点词表使用这条链路。个人库由用户拥有，机构库由
机构拥有并向成员提供只读访问，机构管理员可写。

### 题目资料（LearningResource）

题目资料是试卷、练习册、作业、题单或单题的来源容器，保存原文件、元数据、识别状态和
`ResourceQuestion`。它的默认检索策略是 `questions_only`，不会自动创建普通知识库的
`Document/Chunk`，学生答案也不会进入 RAG。

题目资料可以关联一个可见知识库，用该库受控词表解析题目 `kc_ids`。在尚无学习证据时，
更换关联会事务性重映射；产生错题或作答证据后会锁定，避免改写历史学习语义。

### 结构化题目（ResourceQuestion + Question）

`ResourceQuestion` 保存题号、章节、页码、原文件区域、分值、置信度和核验状态；`Question`
保存题干、题型、选项、答案、解析和知识点。资源题的 `Question.quiz_id` 为空，不属于普通
AI 测验。

AI 识别结果必须由用户校对。`pending` 题不进入真实作答、FSRS、掌握度、画像、报告或推荐；
用户可以核验、拒绝或明确选择加入错题本。

### 真实作答（AssessmentAttempt）

一次真实考试、作业或练习记录使用：

~~~text
AssessmentAttempt -> AssessmentAnswer -> ResourceQuestion -> Question
~~~

状态只能 `draft -> submitted -> graded`。草稿允许整体替换或部分更新答案；提交后学生响应
锁定；最终核验才会写入掌握度与错题。客观题由服务端判分，主观题最终核验必须明确正确性。

### 错题（ErrorItem）

`ErrorItem` 是派生学习记录，不是文件分类。它可以来自普通测验判错、题目资料中人工明确
选择，或真实作答最终核验为错误。`pending` 错题不进入复习；`verified` 后才进入 FSRS、
变式练习和学习状态。

## 学习闭环

~~~mermaid
flowchart LR
    DOC[教材 / 讲义 / 笔记] --> KB[KnowledgeBase]
    KB --> RET[检索 / 引用 / 辅导]
    SRC[试卷 / 练习册 / 作业 / 题单] --> RES[LearningResource]
    RES --> RQ[ResourceQuestion]
    RQ --> REVIEW[人工校对与核验]
    REVIEW --> ASSESS[AssessmentAttempt]
    REVIEW --> ERROR[ErrorItem]
    ASSESS -->|最终核验为错误| ERROR
    ASSESS -->|最终核验| MASTERY[MasteryRecord + MasteryLog]
    ERROR --> FSRS[FSRS 复习]
    FSRS --> MASTERY
    MASTERY --> PROFILE[画像 / 报告 / 推荐 / 计划]
~~~

掌握度只能由 `apply_mastery_evidence` 边界写入。当前有效证据仅包括真实 Quiz
作答、到期 FSRS 复习、最终核验的 AssessmentAnswer 及其申诉纠正。阅读资料、
普通对话、AI 解释、Explain-back 反讲反馈、辅导小结、计划任务完成和未核验题目都不更新
BKT。Explain-back 只写 observation-only 反馈记录；对话反思和辅导小结只写
`LearnerInsight`，供用户查看和删除。

`evidence_state` 由有效 `MasteryLog` 的独立 `evidence_id` 数量派生，不从
`p_mastery` 先验或历史 `confidence` 反推：0 次为 `unobserved`，1–2 次为
`estimated`，3 次及以上为 `observed`。只有 `observed` 才能进入稳定“薄弱”或
“已掌握”叙述、补强推荐和报告归因；其余状态优先收集证据。

## 运行组件

| 组件 | 职责 | 当前边界 |
|---|---|---|
| Next.js Web | 学生、教师、管理员界面和同源 API 访问 | 不保存权威业务状态 |
| FastAPI API | 鉴权、邮箱所有权验证、权限、状态机、SSE、事务和业务契约 | 同步请求不承担长耗时摄取，聊天附件也在独立子进程解析，不在请求线程直接解析文档 |
| ARQ Worker | 文档摄取、题目识别、导出、清理、报告等异步任务 | 与 API 分进程启动；知识增强 claim 同时保存 `enrich_job_id` 与 `Document.version`，旧版本任务不能回写新分块/KC或提交终态 |
| MinerU Basic 服务 | 扫描件、复杂表格、数学公式 PDF 页面的独立受限结构化解析容器 | ARM64/x86 ONNX CPU Basic 模式（无 GPU 默认依赖）；普通文字页走轻量路径，视觉模型仅作图表补充与失败兜底 |
| PostgreSQL | 关系数据、状态机、审计、RLS、多租户 | migration 使用独立高权限连接 |
| Redis | 限流、预算、缓存、任务队列、虚拟时钟 | 不是长期事实存储 |
| Milvus | 文档 Dense、原生 BM25 全文检索和独立答案缓存向量 | HNSW 使用 COSINE；BM25 Function + Jieba Analyzer + SPARSE_INVERTED_INDEX/BM25；两路均带租户和知识库过滤 |
| 对象存储 | 知识库原件、题目资料、错题来源、聊天附件、导出包 | 下载统一经过授权 API |
| ModelGateway | live/record/replay/stub、重试、熔断、降级与计量 | stub 结果不得当作真实质量证据 |

### 任务准入、供应商配额与流传输

[TaskAdmission](../packages/core/src/eduagents_core/runtime_resources.py) 限制每进程的活动任务和等待者，
队列满或等待超时会明确拒绝；[HarnessRuntime](../apps/api/src/eduagents_api/harness_runtime.py)、
[模型网关](../packages/core/src/eduagents_core/gateway/openai_gateway.py)和检索服务分别使用自己的准入边界。
同一任务另由 PostgreSQL advisory lock 串行化。这些进程上限不会自动汇总成整个部署的容量；
增加 API/Worker 进程会增加本地并发，连接池和下游资源仍需按部署配置。

实际供应商尝试统一经过 [provider_calls](../packages/core/src/eduagents_core/gateway/provider_calls.py)。
[Redis 配额](../packages/core/src/eduagents_core/gateway/provider_quota.py)按供应商组与凭据哈希划分账户，
跨 API/Worker 协调一分钟 RPM/TPM、并发租约和 Retry-After 冷却；同组模型可共享额度，BYOK 凭据各自隔离。
TPM 先预留估算输入与输出预算，再用实际 usage 校正；usage 缺失时保留估算。配置强制额度而 Redis
不可用时停止调用；只协调冷却时可降级。SDK HTTP 自动重试关闭，由网关有限重试并加入抖动，
每个 HTTP 尝试重新准入，流建立后失败不透明重放。逻辑调用、HTTP 尝试与实际费用不是同一计数。
Ollama Embedding 同样经过共享配额；JSON解析与冷却通知异常也执行有限结算。流式增量可以在
不同Task内读取，但共享同一请求截止时间；lease heartbeat同时续期active键TTL。

聊天订阅使用 [ChatEventBuffer](../apps/api/src/eduagents_api/chat_buffer.py)，合并相邻 token，
超过事件或字符预算时返回 `CHAT_SUBSCRIBER_TOO_SLOW` 并停止该订阅；后台生成继续按既有规则落库。
教育任务进度使用 [TaskEventBuffer](../packages/core/src/eduagents_core/harness/stream_buffer.py)，默认
128 事件/4 MiB，仅合并同次尝试同身份的进度；溢出发送 `HARNESS_STREAM_OVERFLOW`，任务仍运行至
检查点/终态并持有准入。教育任务的物理订阅取消继续传播取消。进度缓存不是结果存储，聊天仍保存
最终回答；进程退出后的恢复依赖 PG 检查点而非 SSE 重放。

`GET /api/admin/runtime-metrics` 返回当前 API 进程的有界计数、活动/等待数、最多 1024 个耗时
样本的 P50/P95/P99、连接池状态和供应商尝试比例。它不是跨进程监控聚合，也不代表生产吞吐能力。

### 文档构建与检索发布

`0047` 将 `Document.version`（当前构建代际）、`published_version`（可检索代际）和
`Chunk.document_version` 分开。重建期间保留已发布内容；新子块全部完成索引后，
[摄取服务](../apps/worker/src/eduagents_worker/ingestion.py)在文档行锁事务内切换发布代际、
递增 KB 缓存版本，并写入旧代际清理 outbox。失败或过期任务不能覆盖现有发布，首次构建失败则无可检索内容。
向量写入与 PG 发布不是分布式事务；预先记录的 `vector_build` 精确点 ID 与 `doc_generation`
清理任务处理孤点和旧代际，不能用整文档删除误伤新版本。

[上传意图](../apps/api/src/eduagents_api/document_ingest.py)先与文档一起提交，再保存原件和投递
稳定 ARQ job ID。[分钟级恢复扫描](../apps/worker/src/eduagents_worker/document_recovery.py)从 PG
恢复投递失败、核验原件大小/哈希和回收超时 claim；Redis watch 不再是唯一恢复事实。
恢复扫描在行锁内复核当前认领、heartbeat和原件就绪状态，避免快照之后的合法认领、续约或文件
保存被旧扫描覆盖。
队列故障时已保存文件保持待恢复，缺失原件或执行重试耗尽明确标为失败，不伪装已入库。

[来源核验](../apps/api/src/eduagents_api/document_visibility.py)在同一读快照检查当前成员权限、
tenant/KB/doc、子块原文、embedding 状态和发布代际。Dense/BM25 候选先核验再融合，失效候选
可触发有限扩召，默认最多两次补查、至多四倍候选；Query Embedding 每次检索仍只计算一次。
答案缓存命中、资料阅读、引用提交、讲解与计划资料也检查发布来源。旧 payload 缺少
`document_version` 时按当前 PG 子块核验兼容；显式不一致版本被拒绝。核验快照不涵盖
完成后发生的删除，后续读取/提交仍需核验；有限补查可能无法填满候选。
原文引用接口在单条授权JOIN中读取引用、父块与同源相邻块，限制相同文档、租户和发布版本；
预览接口也重新核对当前机构成员权限，缓存中的机构范围不能授予已撤销的权限。

### 原生 BM25 与混合检索

~~~mermaid
flowchart LR
    CHILD["父子分块中的子块 (无前缀原文)"] --> EMB["Qwen3-Embedding 0.6B Dense (1024维)"]
    CHILD --> TEXT[heading_path + 子块原文]
    EMB --> HNSW[HNSW / COSINE]
    TEXT --> FUNC[Jieba Analyzer + BM25 Function]
    FUNC --> IDX[SPARSE_INVERTED_INDEX / BM25]
    Q[原始 Query] --> QE["Qwen3-Embedding 0.6B Query (带官方检索指令)"]
    Q --> IDX
    QE --> HNSW
    HNSW --> RRF[RRF]
    IDX --> RRF
    RRF --> RERANK[现有 Rerank / 引文选择 / final_k]
~~~

默认本地/服务器 Embedding 统一采用 Ollama `qwen3-embedding:0.6b`（1024 维），严格区分
Document 编码（原始文本无前缀）与 Query 编码（`Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:<query>`），
并在 RAG 集合名、语义答案缓存空间及 LearnerMemory 命名空间同步隔离向量模型版本，禁止跨模型混用旧向量。

之前的 Milvus 稀疏路径由 Python 用固定 avgdl=512 编码 TF/长度近似，并以 IP 排序，
没有真实语料 IDF。现在入库只写 Dense、原始检索文本和 payload，Milvus Function 生成
稀疏表示；查询端直接传原始字符串。IDF、文档长度统计、平均长度和归一化由 Milvus 处理。
共享 Collection 的语料统计覆盖该集合，租户/知识库过滤只限制可返回的文档，不产生每租户独立 IDF。
多租户受控实测中，另一租户增加词项文档改变了原租户的 BM25 分数，但没有越权返回。

`RetrievalService.retrieve` 同时启动 Dense（含 Embedding）和 Sparse 两路任务；每次至多两路，
服务信号量限制跨请求并发，单路超时包含排队时间。Milvus RPC 被取消后仍可能运行到 SDK 超时，
其信号量保持到真实线程退出。用户取消会取消并收取两路任务；单路失败默认允许另一条成功路径降级，
通过结构化日志、`RetrievalResult.errors/timings_ms` 和 debug 接口保留原因。两路都失败或关闭降级
时抛出 `RetrievalError`；Sparse 开关关闭后仍只执行原 Dense 链路。RRF、Rerank、权限过滤和四阶段
debug 列表保持原设计。`retrieval_parallel=False` 保留顺序执行以便配对测量。

Qdrant 仅保留离线迁移/历史评测兼容，正式依赖不包含该客户端；历史 TF 近似封装在隔离工具中，Milvus 主链路不调用该编码器。
答案语义缓存使用独立 Dense-only Collection，迁移时可用 `MILVUS_ANSWER_CACHE_COLLECTION` 固定旧名称。

见[容器部署步骤](development.md#依赖服务)启动 PostgreSQL、Redis 和 Milvus。API、Worker 和
Web 各自运行。对象存储可按 `.env` 使用 MinIO 或文件系统。旧 Qdrant 部署须冻结写入并完成离线复制后切换 Milvus；正式 API/Worker 显式拒绝旧后端。

教育 Agent 使用 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 原生
Python SDK 和运行时，固定版本 `0.2.2rc2`。DSH 拥有模型与工具循环、会话日志、恢复和
自动历史压缩；应用没有 `Workflow(phases, transitions)` 执行器，也不依赖 LangGraph
运行教育任务。Harness 和图编排是不同层次的概念，使用 Harness 本身不代表必须弃用图。

模型窗口默认为 1000000 tokens，输出硬上限为 393216 tokens；实际路由、BYOK 和回退模型
均按 [声明容量](../packages/core/src/eduagents_core/gateway/capacity.py)检查输入加输出预算，
未知部署需要配置实际容量。估算包含工具 schema、推理字段和图片占位，不是精确 tokenizer。
摘要输出预算默认随窗口/历史自适应：初始为窗口的 1/16，实际压缩取此值与
`max(512, 历史估算 tokens / 4)` 的较小值，再受模型输出上限约束；没有固定从 2048 tokens 开始的策略。
原生归档默认独立限制为 100 MiB 解码文件字节，base64 入 PG 会额外膨胀；它与 token 窗口
互不替代。运行时使用 SDK `0.2.2rc2` 的公开 Session、resume、close 和初始化/关闭超时接口，
工具按公开 `name/description/parameters` schema 和 `exec.callId` 身份核验；宿主不解析或编辑
不透明原生日志，也没有接入可注入的外部/增量 Session store。

正常聊天和教育任务通过 `RuntimeManager.lease()` 复用健康的原生进程，完成一轮后进入 idle。
身份键包含用户、租户、业务线程、原生 Session 和上下文代际；模型容量、工具、Prompt Bundle、
插件和 Skill 摘要变化会重建进程。归档摘要还会检测其他 Worker 已提交的新版本。每轮重新绑定
Handler、fencing 和 Memory Guard；空闲时释放请求闭包，保留有界原生状态。原有 PostgreSQL
会话锁及条件写入仍决定跨进程所有权，本地缓存不能替代它们。

标准 Python MCP SDK `1.30.0` 在 `/mcp` 提供 Streamable HTTP，并独立核验登录、用户状态和
租户权限。原生进程使用官方 `@deepseek-ai/dsh-mcp-client`，连接同一个服务工厂创建的私有
回环端点；此绑定直接复用当前 `EducationTools` 的检索、原文阅读和 Memory Handler，因此
TaskEvidence 与记忆依赖登记发生在工具数据交给模型之前。API 的外部 MCP 客户端使用独立、
有界、五分钟的临时证据注册表，不建立另一套持久 Agent 或 Memory。

模型只得到原生 Registry 中经服务端精确授权的 Host、MCP 和 `skill` Schema。模型响应登记
调用 ID/参数后，官方 `tools/pre-execute`、单调 Tool Guard 和 `tools/post-execute` 再检查身份、
任务状态、输出预算与上下文代际。未授权 Native 工具、任意 Shell、文件写入和动态 MCP 地址
均不开放。MCP 只读；正式回答、题目、计划及用户确认继续走原有宿主核验和事务。

官方 `dsh-skill`、`dsh-skill-filesystem`、`dsh-tool-skill` 从受控包目录发现六个教育 Skill。
原生会话先发布元数据目录，模型按需调用 `skill` 加载正文。新任务默认 `edu-v3` 将教学策略
交给 Skill，业务约束仍由宿主执行；已固定的 `edu-v1`/`edu-v2` 和离线评测默认保持可复现。
不扫描用户/项目 Skill 目录，不提供任意附属文件读取。

原生 Compaction 继续经过 `/model` 和 ModelGateway，压缩阶段无工具、不注入业务 Policy、
不向普通 SSE 输出摘要。原生 `sessions.flush()` 在模型/工具边界及 idle 时持久化；宿主等待
与本轮 activity ID 匹配的 flush 回执再复制不透明归档。Memory 撤销仍更新持久代际，运行中
调用由 Guard 取消，受影响 idle Runtime 定期校验后销毁；无关会话继续恢复。已经发出的流式
文字和外部 MCP 客户端保存的数据不能被此机制追回。

`harness/task.py` 只管理任务准入、确认、取消、检查点和结果状态，一次调用提交一个原生
Agent turn。`education/` 定义学情读取、知识库/网页检索、资料阅读、目标分析和结果提交
工具。Agent 根据工具反馈选择搜索、阅读、提交或修正；服务端决定结果是否合格：

教育任务在合格提交前发送 `tool_choice=required`，进入完成或待确认等停止状态后撤下
本次模型请求的工具，让原生运行时结束当前 turn。普通聊天和历史压缩保留自由文本响应；
检索、阅读和提交工具的执行顺序仍由 DSH 选择。

- 问答引用必须来自本任务已授权且仍有效的检索资料；独立评审不能确认支持时，要求修正或明确标记核验限制。
- 出题前必须接受蓝图；需要用户确认时不注册出题提交工具。题卷校验数量、题型、难度、
  知识点范围和 schema，独立 critic 可以要求有限返工。
- 计划修正天数、预算、先修顺序和授权资料引用；确认后只允许发布已确认版本。
- 辅导每轮只推进一次提示权限；自报“懂了”只产生定性反馈，不写掌握度证据。

知识库证据分为任务注册表 `_evidence_registry` 和活动集合 `evidences`。注册表按 Chunk ID
去重，保存预算内的合法历史资料；活动集合以跨查询排名融合选择，并为最近完成的查询保留
约三分之一名额。不同查询的原始相关性分数不作比较。退出活动集合的资料仍可由
`read_material` 读取或在 `submit_answer` 引用。QA 章节扩展只合并同文档、同课程和指定
标题范围的资料，不覆盖此前注册表。

实际链路为 `search_knowledge_base → RetrievalService → 当前来源核验 → 注册表合并/活动选择
→ read_material/submit_answer → 来源核验/答案支持核验 → 再次来源核验 → cited_evidences`。
PG 核验检查租户、课程、子块、原文和文档版本；机构成员授权重新查库，历史范围不能保留
已撤销的权限。最终引用按回答来源顺序独立保存，SSE 只发布一次被接受的引用集合。

每条查询记录 running、success、empty 或 failed；尝试开始前消耗预算，完成有效检索
（包括空结果）后才设置 `kb_searched`。成功/空结果去重，失败最多尝试两次，知识库每轮
总计最多 12 次尝试，网页预算独立为 8 次。取消会传播并保留失败状态和已花预算；相同请求
恢复不会重置。`confident` 从仍完整留在活动集合中的有效查询证据推导，后一条低置信查询
不会无条件覆盖前一条结果。服务失败、检索为空和实际拒答分开记录。

默认注册表上限 128 个 Chunk、正文总计 128000 字符，每块正文最多 12000 字符；活动
集合最多 32 块/24000 字符，一次阅读最多 12 块/24000 字符。模型工具回复和核验资料正文
还受 `harness_context_window_tokens / 4` 字符的保守限制，原生 Harness 继续负责总上下文
窗口与历史压缩。查询、注册表和授权范围进入现有任务检查点；新轮次清空，恢复保留，范围
改变会使旧证据失效且不退还已花预算。调用方不能覆盖内部注册表和预算。

新计划默认用一个原生 Harness 会话。模型依据目标、作答证据和已检索教材设计知识点活动，
工具将这些活动编排到指定天数，建立步骤依赖并约束每日分钟数。学生确认或编辑后，工具再次检查并经计划服务保存。

`0046` 的 [发布意图](../apps/api/src/eduagents_api/plan_publication.py)与已接受确认的 TaskRecord
在同一事务提交，独立于模型尾声和 Redis。用户生命周期锁分配单调确认代际，后来确认的计划
使较早待发布意图失效，按用户确认顺序决定唯一 active 计划。[finalize_plan](../apps/api/src/eduagents_api/services.py)
在同一事务保存 Plan、资源、归档旧 active 和发布终态；重复确认返回既有结果，删除正式 Plan
仍保留发布墓碑，旧重放不能复活它。[恢复 Worker](../apps/worker/src/eduagents_worker/plan_publication.py)
按 lease/token 有限补偿，重新检查账号和当前机构/课程权限，不重启模型；保留期结束删除 Harness
会话不撤销已提交确认。业务拒绝停止自动恢复，瞬时故障退避重试，达到预算后仍需人工排查/用户重试。

显式选择 `PLAN_GENERATION_MODE=team` 时，`edu-v2` 启用资料研究、规划草案和独立审查角色。
协调者通过 `delegate_agents/collect_agent_results` 委派任务和获取经过检查的交付物，
每个子任务启动自己的 DSH SDK 会话，不共享其他角色的对话归档。研究可有界并行；
规划必须使用已完成的研究报告，审查必须绑定一个确定草案及其教学内容哈希。
审查不通过可有限返工；用户确认时改动内容也需要新审查，不能沿用旧批准。

计划步骤用 `step_key/learning_phase/depends_on` 表达本计划内的教学依赖；这些引用键
不代替服务端 UUID `task_id` 或 `plan_id`。程序检查未观测主题基线、每个练习知识点的
先行教学及其依赖链、先修顺序、复习来源；独立审查再核对任务文字和真实工作量，
包括 prerequisites、baseline、time_budget、resources、outcomes、review_timeline 六项。
模型审查仍可能误判，通过检查不等于已经证明实际学习收益。

宿主负责任务准入、父子身份、交付物、共享调用/估算费用预算、全局子任务并发和持久化。
DSH 负责每个角色内部的模型/工具循环；没有重新引入宿主阶段执行器。本实现通过领域
委派工具启动独立 SDK runtime，未接入 DSH 的 `ctx.subagents` 插件通知树或 agent-team IM。
恢复时重新接纳原来委派的未完成任务，保留已完成成果；取消传播到子任务，显式重试保留
输入、身份和提示词版本。模型 HTTP 重试可能产生额外尝试，调用预算按网关逻辑调用计数。

问答、蓝图与题卷、辅导各自继续使用专用单会话 Harness；计划中的练习和辅导以
`parent_thread_id` 关联已确认计划，真实作答仍经过统一业务服务。没有为每个简单动作
强制启动全部协作角色。架构选择借鉴
[DSH 子 Agent 的隔离与委派](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/subagent.md)、
[Anthropic 多 Agent 研究系统](https://www.anthropic.com/engineering/multi-agent-research-system)和
[Magentic-One 的进度检查](https://github.com/microsoft/autogen/tree/main/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat)。

跨会话记忆通过 `search_learning_memories` 暴露给问答、练习、计划、辅导和普通聊天。
宿主服务使用本人身份及当前课程范围读取最近 100 条记录，按知识点名称/别名、中文双字
和英文词重叠排序，最多返回 4 条、序列化后不超过 6000 字符。
`MEMORY_SEMANTIC_MODE=auto` 可复用已配置的 live 嵌入，`local` 使用 FastEmbed 的
`BAAI/bge-small-zh-v1.5` 中文 512 维模型，仅为记忆做有界语义计算，不改变知识库向量。
语义相似度与词法/知识点匹配融合；嵌入异常或超时退回词法，`disabled` 只用词法。
只对当前用户/课程范围中的有效观察使用持久化向量，返回前再次核对具体记忆版本及有效状态。
无匹配时返回空，不让模型补造过去的学习经历。共享答案缓存排除启用
记忆且已有记录的用户，避免机构成员共用个性化回答。

Guided Plan 的 `prepare_context → prefetch_memories → LearnerMemoryService.search →
register_dependencies → GuidedPlanTools.input → HarnessGateway` 在首次模型请求前按本轮
目标预取最多 2 条授权记忆。原文每条最多 600 字符，完整 JSON 不超过既有 6000 字符和
上下文预算，超时 4 秒；关闭个性化不查询，无匹配/普通故障记录 trace 并继续基础规划。
本轮工具实例暂存结果，相同查询默认只返回已注入 ID；显式 limit 重新检索并核对版本，
原生代际已撤销仍停止执行。预取结果不另存进 Task State 或长期记忆表。
目标起步计划及团队辅助角色不召回课程 Memory 正文；恢复准入在原有用户短事务锁内检查旧依赖
的版本、有效期和课程范围，必要时保留业务草案并换代重建。普通快照查询故障可降级，
上下文准入与代际检查失败仍终止执行。

规划和课程 QA 的动态画像位于 User JSON `input.profile_context`，计划记忆位于
`input.historical_memories`；普通聊天的 User `chat_reference_context` 包含画像和本轮
教材片段。普通聊天的画像和本轮教材只作每次模型请求的临时 User 投影，原文不写原生归档，
恢复和工具迭代仍能使用本轮数据；已生成的历史回答保持既有保留语义。
System 只保留静态规则，恢复和重建通过公开 SDK 接口传入本轮 User 数据。
后台 Reflection 使用独立 System 提取规则和 User JSON 知识点词表/消息范围/原话。
用户本轮目标、课程与时间预算约束计划；正式作答决定正式学情，用户纠正用于解释旧观察，
冲突先澄清或短验证。历史 Memory 不能直接改 BKT/FSRS，不复制完整 Plan；正式 Plan
仍由受权限控制的业务服务读取。角色分离不能单独证明模型不会受恶意原文诱导。

普通对话提取必须逐字匹配真实学生消息，记录来源消息、会话和观察时间；辅导小结单独
标识为 AI 观察，只记录来源会话，不冒充学生原话。同一 KC 优先用户纠正，否则采用最新
观察。`learner_memory_heads.current_id` 决定当前状态，物理删除或裁剪后空指针表示失效，
不能从剩余历史记录重新选最新。自动观察默认 90 天有效，用户纠正不自动到期；新观察
与主动纠正冲突时保留纠正并报告需要确认。来源事件幂等与内容相同分开：新消息即使原话
相同也能更新观察；不含原文的事件凭证阻止旧事件重放。

默认容量为 20 条用户纠正、60 条当前自动观察、17 条历史和 3 条偏好建议。裁剪优先保留
当前观察，历史优先淘汰过时/抑制/过期记录；普通裁剪不删除用户纠正。迁移前已超过纠正
容量的记录保留，用户删除至容量以下后才能增加新纠正。单条删除阻断相应来源事件，课程/
知识点/全部删除使用对应水位，不用永久文本指纹禁止未来新信息。

聊天每五轮将确定的消息终点写入 PG，再投递 ARQ。Worker 按持久游标处理至多五条学生
消息片段，每段最多 2000 字符；长消息保留 offset 继续处理。只有来源/权限/策略版本检查
及记忆事务成功后才推进。90 秒 lease 防止重复并发模型调用，每个失败批次最多三次，
未成功的范围保留；分钟级元数据扫描恢复队列失败和过期 lease。

新增/修改记忆将向量标为 pending，由现有 ARQ 预计算。模型配置、正文及条目 revision
组成 `embedding_key`；用户锁下领取短 lease，锁外计算，再核对条目版本、lease、当前 head
和个性化状态后写入。失败原因和三次预算持久化。查询优先使用已有向量；已有词法命中时
缺失向量交给后台，无词法候选时最多补算两条，异常保留词法降级。

提取策略 revision、单条记忆 revision 和原生会话 context_generation 分离。工具结果进入
模型前，在与撤销相同的用户事务锁下登记实际 Memory ID/版本；依赖保存在宿主 PG，
Compaction 不会丢失。单条控制只使依赖它的上下文失效；全局关闭/清空扩大到 Memory
和已使用画像的上下文，遗留未知归档保守重建。画像先在同一用户锁下登记
`_profile_context_used`，关闭个性化后即使没有 Memory ID 也不能继续注入旧画像。
这只记录使用事实，不是每次掌握度变化的画像版本依赖。全局提取 revision 变化不清空无关会话。

模型请求、工具回注、Checkpoint、回答落库与正式 Plan/Quiz 提交校验固定代际；等待中的
异步调用另以 100 毫秒轮询发现撤销。旧代际返回 `HARNESS_CONTEXT_INVALIDATED`，不能
覆盖新代际 State、Pending 或归档。锁内不等待模型、Embedding 或整个 Agent。重建使用
SDK `0.2.2rc2` 公开新 Session 接口，保留合法草案/正式成果，舍弃旧工具结果及派生模型
输入；不解析或改写不透明 Session/Compaction 文件。

失效审计仅存 ID、代际、原因和时间；不备份旧 Archive，临时运行目录随关闭清理。
个性化关闭同时停止读取和自动提取，重新开启只提取新消息，已保存记忆仍可管理。
删除长期记忆不会删除原聊天历史、已提交业务成果或撤回已发送的 token；TTL 在扫描前的
既有上下文依赖窗口及子 Agent 的独立撤销竞争仍是测试边界。

设计借鉴 [Mem0 的记忆检索](https://github.com/mem0ai/mem0)和
[LongMemEval 的更新、时间与无证据任务](https://github.com/xiaowu0162/LongMemEval)。
`eval/run_memory_eval.py` 是项目自己的小型合成回归集，不是 LongMemEval 官方测试或真实
教学效果评估；隔离数据库测试另验证跨用户/课程隔离、删除回放和并发回写。

评分、掌握度、FSRS、计划归因和数据库结果落库仍由业务服务处理。独立评审、评分解释等
单次模型服务直接调用 ModelGateway；不能将“教育 Agent 使用 DSH”理解为所有模型调用
都必须进入 Agent 工具循环。

教学提示词集中在 core 包的 `education/prompt_versions/`，JSON 资源随安装包分发。
`EDUCATION_PROMPT_VERSION` 选择新任务的教学策略；任务第一次运行保存版本与 SHA-256，
确认和会话恢复沿用该版本，内容不一致时拒绝恢复。提示词调整需要新增版本并保留旧资源，
回滚通过切回旧版本完成。任务角色、工具 schema、来源检查、用户确认与辅导权限仍由当前
业务代码定义；可进化的教学文本在这些约束之前注入。问答与题卷的独立评审保持固定。

离线提示词进化借鉴 [GEPA 的反馈反思方法](https://arxiv.org/abs/2507.19457)，目前实现一个
候选的生成和成对比较，没有引入完整 GEPA Pareto 搜索。`eval/run_prompt_evolution.py`
将合成教学案例分成调优集和留出集：只有调优反馈进入候选生成，留出集用相同模型配置和
固定评审标准比较原生 Harness 的实际成果，默认重复两次，并交替执行两个版本。
报告包含两个版本的实际成果、版本哈希、案例/评审哈希、按任务质量、校验错误、调用次数、
token、费用和模型延迟，便于教师检查具体输出。
发布建议要求每项任务至少两个不同留出案例、每案例至少两次运行，真实模型证据完整，
候选无留出违规、各任务质量不退步、总体质量提升且费用/调用增长不超过 25%。建议不激活
版本，模型评审只作为教学质量代理指标。固定资料替身隔离检索差异，不能评估实际检索质量。
用户反馈可经人工核验和脱敏后扩充调优集，程序不读取用户历史、不写应用数据库。
开发桩只验证运行路径，永远不能产生可发布的质量结论。

`eval/run_agent_ablation.py` 比较单次直接提示词、单 Agent Harness 和协作 Harness，
使用相同提示词版本、合成资料、配置模型和固定匿名成果评审，轮换运行顺序并保存逐例结果。
`education-v2.jsonl` 是项目自编的 112 条合成案例，调优/留出各 56 条；重复模板和模型评审
偏差仍存在，不能称为公开 benchmark。报告分开显示完成、契约/教学问题、工具错误、
调用/费用、实际墙钟耗时和独立 Agent 记录，所有报告位于仓库外且不读取用户学习历史。
提示词版本评测的发布门槛继续适用；更高协作成本本身不证明教学质量更好。

普通聊天带记忆工具时继续通过流式模型入口执行。兼容网关收集工具名/参数分片、
推理字段和终止原因，工具参数与推理文本不会作为答案 token 展示；实际用量或缺失用量时
的估算包含这些字段。平台直连、候选路由和 BYOK 均保留工具结果，取消期间仍结算已接收输出。

DSH 使用 `sdk-minimal`，关闭默认 shell、文件工具和额外模型重试。Cordis 适配器经带临时
随机令牌的 localhost 桥进入 ModelGateway，不向运行时提供真实密钥。BYOK、预算、用量
记录和回放由网关统一管理，每个原生模型请求及压缩请求都有独立计量引用。图片只作为
当前请求的模型输入覆盖层，原生日志保留文字；内联图片和模型密钥不写入原生归档。

会话的业务状态、确认载荷、原生 session ID 和原生日志归档保存在 FORCE RLS 的
`harness_sessions`。工具完成和下一次模型请求前保存检查点，运行时关闭后保存最终日志；
这保证会话可在另一个 API 进程恢复，但不声称模型调用具备事务性 exactly-once。
PostgreSQL advisory lock 串行化同一任务；已完成的确认和同一请求重放返回既有结果，
经过检查的成果不因最终模型确认失败而丢失，结果落库由业务服务幂等处理。

同一聊天会话的普通、附件和检索问答共享原生历史。每次 turn 使用独立进程和临时目录，
结束、超时或取消后回收。原生会话压缩保留近期历史并摘要旧对话；搜索按工具和规范化
查询去重，每轮最多 3 个新查询、每个 turn 最多 8 次查询，累计保留至多 24 个知识库来源
与 14 个网页来源。原生模型请求数量、上下文窗口、并发和超时均有配置上限。
首次搜索失败明确报错，后续搜索不可用可以保留已有来源并报告降级。外部资料先审核和
过滤，再进入主 Agent 及独立评审。测试使用真实 DSH 二进制和替代模型，不证明真实模型
的教学质量或相对成本收益。

## 前端信息架构

学生核心工作流固定为今日 `/today`、课程 `/courses`、练习 `/practice`、计划 `/plans` 和
成长 `/growth`。桌面侧栏的 `PRIMARY_NAV_ITEMS` 另保留对话 `/chat` 作为随时可用的上下文
学习工具；学习计划聚合页从账户菜单、今日和课程工作区进入。机构 `/orgs` 按登录后一次
`/api/orgs` 结果条件显示，请求失败时 fail-open 保持显示。

高亮由显式别名表 `NAV_HIGHLIGHT_ALIASES` 决定（`/tutor`→`/chat`、`/quiz`/`/reviews`→`/practice`、
`/materials`→`/courses`），不使用通配前缀推断，避免一个新路由静默改变高亮。

课程工作区 `/courses/[kbId]` 就是知识库本身，四个 tab：资料、指南、知识图、计划（`?tab=`）。
「知识图」是课程级 Learning Map（full 模式）：该库全部知识点与先修边，按章展示，跨章直接前置
一并带出并标注；节点只显示证据档与定性档位词，掌握度数值不出境。库级图没有「计划任务」这个
锚点，所以分层在前端按给定边的最长路径算 —— 那是布局决策，不新增任何依赖关系；先修关系成环时
残留节点排在末列并如实提示，不静默丢弃。

学习计划详情里的「知识点学习路径」有两个等价视图：默认的**依赖图**把后端 `kc_dependency`
的拓扑层画成列、把后端给出的先修边画成连线（前端只做布局，不推断依赖关系，也只画两端
节点都在渲染集合里的边）；「列表」视图逐层列出同样的节点，窄屏与逐条阅读时更好用。
计划图只覆盖当前计划的目标 KC 及其递归先修闭包。全库知识图由
`GET /api/kb/{id}/kc-graph` 提供，并在课程工作区「知识图」tab 按章节聚合展示；两者复用真实
先修边，但计划图不会为了补全课程视图而扩大任务范围。

专注会话 `/practice/session?mode=review|quiz&from=<站内路径>` 全屏无侧栏，`from` 经
`safeInternalPath` 校验，站外地址回落到站内默认返回目标。

以下历史路由当前仅作为迁移期重定向存在，不是产品入口；新代码、文档和测试不得继续生成
这些链接：

| 旧路由 | 目标 |
|---|---|
| `/quiz` | `/practice?tab=quiz`（8 类深链参数转发） |
| `/reviews` | `/practice?tab=review`；`?view=errors` → `?tab=errors` |
| `/materials` | `/courses`（按 `kb` / `view=unclassified` / `resource_id` 查库 / 默认四分支） |
| `/tutor` | `/chat?tutor=1&…`，首轮后自动清标记 |
| `/plans?id=` | 页内解析后 → `/courses/{kb_id}?tab=plan` |

重定向是客户端 `router.replace` 而非 `next.config` redirects：当 destination 自带 query 时
Next 不转发 incoming query，深链参数会丢失；需要查库才能确定目标的重定向也只能在页内做。

## 数据与信任边界

- 应用数据库连接使用 `edu_app`（`NOSUPERUSER NOBYPASSRLS`），migration 使用独立连接。
- 事务设置个人租户、机构列表和管理员 GUC；服务层权限与 RLS 形成双重防线。
- 不可见的个人资源通常返回 404，避免泄露资源是否存在。
- 文件上传校验扩展名、大小和签名；文件名规范化；响应带 `nosniff`。
- 删除数据库事实与删除外部对象通过 pending cleanup/outbox 协调，失败可重试。
- 文档摄取/知识增强的 PostgreSQL 写入受构建/发布代际栅栏保护。重建索引会在行锁内递增
  `Document.version` 并清除增强 claim，`published_version` 在完成新索引前保持原值；删除直接删除事实并通过 cleanup 清理向量。增强刷新
  保留旧的 `enriched` 内容直到新一轮向量写入成功，失败只释放本轮 claim，不把旧内容标成不可用。
- 用户导出包含可读取原件，缺失对象记录在 manifest 中而不伪造成功。

## 当前产品边界

| 能力 | 状态 | 说明 |
|---|---|---|
| 学生知识库与学习闭环 | 已实现 | 当前界面仍在收敛信息架构 |
| 多题题目资料和真实作答 | 已实现 | 由学生本人录入和最终核验 |
| 个人/机构共享知识库 | 已实现 | 机构题目资料共享未实现 |
| 教师普通测验导出 | 已实现 | 不是班级成绩管理 |
| 管理员运营和评估界面 | 已实现 | 不属于学生主导航 |
| 完整考试模式 | 计划中 | 缺计时、防作弊、监考、统一交卷等 |
| 班级任务、批量阅卷、成绩管理 | 计划中 | 需要班级与教师工作流数据模型 |

接口和实体细节分别见 [API 契约](api-contract.md)与[数据模型](data-model.md)。


## 历史入口与正式入口（S2）

正式计划默认 Guided；显式 Single 保留作消融实验，Team 保留作可选协作，三者均使用原生 SDK。没有 `_architecture` 的合法历史待确认草案由宿主校验并直接发布，保留 Prompt Bundle，恢复不调用模型；未知旧原生归档用公开接口创建新 Session，保留业务 state。历史团队草案仍要求团队审查。

`legacy-migration` 与 `legacy-vector` extras、`scripts/legacy/` 以及 `tests/legacy/` 仅用于已批准离线迁移。正常会话删除/账号注销使用静态 SQL 按合法 UUID 和 thread 前缀清理实际存在的旧表，无旧运行器导入；缺表与部分旧表均可处理，未知归属保留，`checkpoint_migrations` 不删除。Retention 在旧表存在时继续执行已有留存政策，不创建旧表。

模型工具循环由固定 SDK `0.2.2rc2` 执行；Python 业务提交、HITL、权限和账本不构成第二套模型循环。正式主 CI 在 unit/integration 前启动独立 Milvus，迁移测试强制隔离 PG，不安装历史 extras。`qdrant_points` 等对外对账字段暂时作为旧客户端别名保留，其数据来自 Milvus，不代表旧后端可用。
