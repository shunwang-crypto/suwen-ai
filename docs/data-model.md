# 数据模型与生命周期

> 状态：Active
> 目标读者：后端开发、数据迁移、安全审查和测试人员
> 最终定义：`apps/api/src/eduagents_api/models.py` 与 `alembic/versions/`。

本文描述稳定业务语义，不逐字段复制 ORM。任何 schema 变化都必须新增 migration、迁移测试
并同步本文；已经提交的 migration 不得修改。

## 所有权与租户语义

个人数据通常以用户 ID 作为 `tenant_id`。机构共享知识库采用泛化 owner 语义：

- `knowledge_bases.owner_type=user`：`tenant_id` 是用户 ID。
- `knowledge_bases.owner_type=org`：`tenant_id` 是 `orgs.id`。

`documents`、`chunks` 和向量 payload 继承知识库 owner。历史 `organizations` 和
`users.org_id` 是早期占位；当前机构模型使用 `orgs + org_members`。

题目资料当前是个人资源：

- `learning_resources.owner_type=personal`；
- `owner_id/created_by` 指向用户；
- schema 保留 `organization` 枚举用于未来演进，但机构题目资料共享尚未实现。

知识库和题目资料的 `owner_type` 枚举不同，不能混用。

## PostgreSQL RLS

受租户保护的表启用并强制 RLS。应用事务通过 `tenant_session` 设置：

- `app.tenant_id`：当前个人/owner；
- `app.org_ids`：当前用户所属机构；
- `app.is_admin`：受控跨租户运营或机构管理路径。

GUC 未设置时策略默认拒绝。应用连接使用 `edu_app`（`NOSUPERUSER NOBYPASSRLS`）；migration
使用独立高权限连接。服务层仍需显式校验所有权，RLS 是纵深防御而不是替代。

机构库读取允许 owner 或机构成员；写入需要机构管理员，服务层校验后使用正确 owner 事务。
`usage_log` 的管理员聚合是受限例外。

## Harness 会话与迁移

`0039` 新增 `harness_sessions`；`0040` 将宿主的 `next_phase` 替换为任务生命周期
`status`，并增加 `native_session_id/native_archive`。主键为
`thread_id={kind}:{user_id}:{local_id}`，`kind` 支持 chat、qa、quiz、plan、tutor；聊天普通
模式和检索模式共享 `chat:{user_id}:{session_id}`，其他教育任务按自身 local ID 隔离。

`state/pending` 保存业务成果和待确认内容，`native_archive` 保存原生 DSH 会话文件的
base64 映射。归档只接受 session 目录相对路径并限制大小；真实密钥和内联图片不进入
归档。默认上限为 100 MiB 解码文件字节，base64 映射和数据库 JSON 的实际占用更大；该预算
独立于默认 1000000 tokens 的模型窗口和 393216 tokens 输出上限。归档编码不等同于加密，
访问仍由个人租户 FORCE RLS、账号外键和内部清理权限控制。
`updated_at` 供既有留存任务清理；账号删除级联清除，聊天删除同时清除原生会话和旧状态。

生命周期包含 idle、running、awaiting_confirmation、completed、failed、cancelled。
升级保留既有业务状态和待确认载荷，不重跑旧图；确认可以在新领域工具中继续。
旧 checkpoint 表仍保留，离线导入器支持 `0039` 和 `0040`，不会覆盖已有新会话。
旧依赖仅用于明确执行的历史数据导入；`make migrate` 不再隐式导入旧 checkpoint。

问答/辅导的 `state` 内保存有界 `_evidence_registry`、`_evidence_rankings`、活动 `evidences`、
`_retrieval_queries` 和已消耗的 `_retrieval_budget`，无需新增数据库表。注册表保存授权历史
Chunk，活动集合只决定当前上下文；`cited_evidences` 是最终已接受引用的有序快照。
检索状态区分未开始、执行中、成功、空结果和失败；失败与取消保留尝试计数。相同请求重试
保留预算和证据，新用户轮次重置。旧格式检查点由宿主升级，读取和提交仍检查当前原文、
版本及权限，删除、重建或机构授权撤销会使旧来源失效。

`0042` 新增 researcher、planner、reviewer 会话种类和 `parent_thread_id/agent_name`
及父任务索引。每个协作者有独立原生 session ID、归档、状态和同一用户所有权；父任务
`state` 保存委派输入、成果、实际事件、团队预算与审查内容哈希。关联计划的 quiz/tutor
也使用父任务标识，但不属于规划返工计数。字段与会话继续受到 FORCE RLS 和账号级联删除
约束。降级迁移遇到协作者历史会明确拒绝，不静默丢弃归档。
架构选择和提示词版本在任务首次准入时固定，部署新默认版本不改写已有待确认任务。

## 核心关系

`0041` 为 `learner_insights` 增加来源消息、观察/到期/更新时间、条目版本、用户纠正标识和
active/obsolete 状态。旧记录按创建时间补观察时间，自动观察默认 90 天到期；普通对话必须
有可核验的学生原话来源，辅导小结保留会话归因并标识为模型观察。来源 UUID 是历史归因，
不保证删除原会话后还能打开。每用户保留最多 100 条，管理接口显示全部记录。

`learner_memory_policies` 一人一行，保存提取策略 revision 和全用户提取水位；revision
识别过期提取 Worker，不作为原生上下文代际。`0044` 清空并停用永久文本指纹，增加
Memory `kb_id/scope_key/event_key`、向量工作状态、次数、错误和 lease；保留 `0043` 的
PostgreSQL 向量列。源事件唯一索引为 `(user_id,event_key)`，新事件相同正文仍可入库。

`0044` 增加 `learner_memory_heads`（当前/最新观察指针）、`learner_memory_events`
（无原文幂等凭证）、`learner_memory_boundaries`（用户/课程/知识点水位）和
`learner_memory_cursors`（会话目标消息、已处理消息及 offset、lease 和重试状态）。
Head 指针外键 `ON DELETE SET NULL` 保留失效边界；凭证不因物理删 Memory 丢失。
各表 FORCE RLS 和账号删除级联，游标随聊天会话删除；导出包含这些宿主元数据。

`0045` 为 `harness_sessions` 增加 `context_generation/memory_dependencies/`
`dependency_tracking/context_invalidated`，并新增 `harness_context_audits`。依赖只记录
Memory ID/条目版本，审计不含原文。旧归档标为依赖未知；在受控恢复或控制操作时保守
新建 Session，保留 State/Pending 中合法业务成果。Checkpoint 只允许固定代际条件更新，
旧运行不能覆盖新代际归档或业务状态。迁移降级保留已失效历史状态并清空不再受代际保护
的归档，并设置旧提取器的全局水位防止历史来源回灌，需要停 API/Worker 后执行；不默认
保留包含已删除内容的旧 Archive 副本。

画像依赖在现有 `state._profile_context_used` 记录使用事实，由
[memory_context](../apps/api/src/eduagents_api/memory_context.py)在用户短事务锁下登记。
个性化全局关闭/清空覆盖已使用画像而无 Memory ID 的上下文；单条 Memory 控制只撤销相关
已登记依赖。提取策略 revision、Memory revision、context_generation 和 Plan 确认 generation
各自解决不同并发问题，不能互相替代。旧代际的模型、工具、检查点和业务写入都须拒绝；
重建用公开 SDK 新 Session 保留合法成果，不解析旧日志。

~~~mermaid
erDiagram
    USER ||--o{ KNOWLEDGE_BASE : owns
    ORG ||--o{ ORG_MEMBER : has
    ORG ||--o{ KNOWLEDGE_BASE : owns
    KNOWLEDGE_BASE ||--o{ DOCUMENT : contains
    DOCUMENT ||--o{ CHUNK : splits
    KNOWLEDGE_BASE ||--o{ KNOWLEDGE_COMPONENT : defines

    USER ||--o{ LEARNING_RESOURCE : owns
    LEARNING_RESOURCE ||--o{ RESOURCE_QUESTION : contains
    RESOURCE_QUESTION }o--|| QUESTION : structures
    LEARNING_RESOURCE ||--o{ ASSESSMENT_ATTEMPT : sources
    ASSESSMENT_ATTEMPT ||--o{ ASSESSMENT_ANSWER : contains
    RESOURCE_QUESTION ||--o{ ASSESSMENT_ANSWER : answers
    ASSESSMENT_ANSWER ||--o| ERROR_ITEM : may_create
    RESOURCE_QUESTION ||--o{ ERROR_ITEM : may_select

    USER ||--o{ MASTERY_RECORD : has
    USER ||--o{ MASTERY_LOG : audits
    USER ||--o{ QUIZ : owns
    QUIZ ||--o{ QUESTION : contains
    QUESTION ||--o{ ATTEMPT : receives
    USER ||--o{ ASSESSMENT_SUBMISSION : owns
    QUIZ ||--o{ ASSESSMENT_SUBMISSION : submitted
    ERROR_ITEM ||--o{ ASSESSMENT_SUBMISSION : submitted
    ATTEMPT ||--o| METACOGNITION_PREDICTION : may_have
    USER ||--o{ METACOGNITION_PREDICTION : owns
    USER ||--o{ EXPLAIN_BACK : writes
    QUESTION ||--o{ ERROR_ITEM : produces
    ERROR_ITEM ||--o{ FSRS_REVIEW_EVENT : reviewed
    USER ||--o{ FSRS_REVIEW_EVENT : owns
    USER ||--o{ LEARNING_EVENT : owns
    QUESTION ||--o{ LEARNING_EVENT : snapshots
~~~

## 账户与组织

| 实体 | 语义 |
|---|---|
| `User` | 规范化邮箱、密码哈希、`email_verified_at`、平台角色、状态、未成年相关字段和套餐；学生/教师/管理员角色在此 |
| `RefreshToken` | 哈希存储、轮换和撤销链；重放会撤销相关 token |
| `PasswordResetToken` | 找回密码的一次性、限时凭据 |
| `Org` | 机构、邀请码、创建者和存储配额 |
| `OrgMember` | 用户与机构关系，角色为机构 `admin/member` |
| `WalletAccount` | 每个用户一行的苏问 AI 额度余额，服务层事务更新 |
| `WalletLedger` | 追加式额度流水；`signup_grant`、消费和充值等变动均保留审计记录 |

平台管理员和机构管理员是不同权限域。

管理员额度调整使用 `WalletLedger.kind='admin_adjust'`，业务凭证写入 `ref`。0015 migration
增加 `(user_id, ref)` 条件唯一索引，仅覆盖 `admin_adjust` 且非空的凭证；调额时锁定账户行，
在同一事务内写流水并更新余额，同一用户同一凭证的重试不会重复入账。

0013 为 `users.email_verified_at` 增加邮箱所有权事实，并在迁移时先检查
`lower(btrim(email))` 的历史碰撞；碰撞会使迁移明确失败，不覆盖或删除账号。无碰撞时历史
用户以 `created_at` 回填为兼容意义上的历史已验证，新注册用户只在邮箱验证码消费成功的
注册事务中写入。数据库同时建立 `lower(email)` 唯一索引；应用层规范化用于查询、登录和限流。

## 知识库与检索

| 实体 | 语义 |
|---|---|
| `KnowledgeBase` | 个人/机构 owner、名称、科目、版本、学习指南配置 |
| `Document` | 上传文件或网页来源、状态、哈希、大小、解析后端、上传者和有界逐页/摄取元数据；`version` 为构建代际，0047 的 `published_version` 为可检索代际（0 表示尚未发布） |
| `Chunk` | 父子分块、页码、标题路径、文本、上下文前缀、知识点和嵌入状态；0047 的 `document_version` 与文档发布代际匹配才可检索 |
| `KnowledgeComponent` | 知识库受控知识点词表和别名 |
| `KcEdge` | 知识点先修 DAG；应用层拒绝成环 |

Milvus 子块集合另存 `id/tenant_id/kb_id/doc_id`、完整 JSON `payload`、Dense Vector 和
`search_text`（heading_path + 子块原文，最多65535 UTF-8字节）。`sparse` 是 BM25 Function 的
输出字段，应用不写入自定义向量。BM25 语料统计属于整个 Collection，权限过滤不隔离 IDF。
旧 IP 集合通过新版本集合迁移；0047 的发布代际新增在 PG 与向量 payload 中，KB 版本仍使缓存失效。
答案语义缓存使用独立 Dense-only 集合，迁移子块时通过显式名称保持其身份。

文档状态由上传进入文本提取、可选扫描页识别、分块、索引、增强或失败；`partial_ready`
表示至少一页成功且部分页明确失败。`recognition_meta_json` 只保存逐页方法、状态、计数和
有界错误码，以及 `source_state`、`ingest_job_id/ingest_document_version/ingest_job_state`、
投递退避、执行重试、心跳和 `published_status` 等恢复元数据；不保存全文、图片/Base64 或模型原始响应。向量库只存可重建的索引投影，关系库
是文档元数据和状态的权威来源。

[0047](../alembic/versions/0047_document_publication.py)按 Document 当前版本回填历史 Chunk，
将 ready/partial_ready/enriched/enriching 的文档视为已有发布，并记录发布状态；未完成的历史
子块精确 ID 按每条最多 128 个写入 `vector_build` outbox，旧中间态补入摄取意图。
这些回填兼容既有语义，不调用 Embedding 或证明历史索引完整。新构建保留旧发布分块，全部子块
索引完成后同事务切换发布/KB 版本并写 `doc_generation` 清理；过期构建只清自身未发布 ID，
旧代际仅在其版本低于当前发布时删除。`(doc_id,document_version)` 索引服务预览与来源核验。
检索、缓存和引用必须核对 PG 当前发布，物理向量存在不等于业务可见。

`KnowledgeComponent` 的 `source_kind` 区分真实语义增强的 `enrichment` 与 stub 摄取建立的
`chapter_fallback`；章节 fallback 使用 KB 内稳定 key 和确定性 UUID，重跑不会生成重复身份。
`superseded_by_id` 只表达有界的 KC 映射关系，采用 `ON DELETE SET NULL`，不删除依赖它的历史题目、
掌握度或学习事件。`stable_key` 仅在非空时受 `(kb_id, stable_key)` 条件唯一索引约束。

stub 文档在 `ready` 前完成章节 KC 与 child chunk 回写；live/record/replay 在语义 KC 覆盖并完成
前保持 enrichment barrier，不能把 fallback 或空词表当作 `enriched`。面向画像的 Quiz 只有在
每道题的 KC 快照通过当前 tenant/KB 校验后才能写入 Attempt、LearningEvent、MasteryRecord 和
MasteryLog；作答链路复用同一批已归一化 KC ID。

## 普通测验与学习状态

`AssessmentSubmission`（0038）保存普通 Quiz/复习的提交身份、原始请求和当前评分结果，
与资料测评的 `AssessmentAttempt/AssessmentAnswer` 是不同实体。
`(user_id, kind, idempotency_key)` 唯一；首次写入使用事务级 advisory lock，已有记录再加行锁，
并与作答、学习事件、FSRS、掌握度和计划归因共用事务。相同标识及内容返回保存结果，内容或
来源冲突返回 409；客户端明确开始新轮练习才创建新标识。记录启用 FORCE RLS，随用户、
Quiz/错题级联删除，进入账号导出，并按真实 `created_at` 留存 730 天。

简答评分异常、缺少分数、错误类型、非有限值或超出 0–1 范围时保持 `pending`。
Quiz 的原始 Attempt 保留 `is_correct/llm_score=NULL`；复习保存提交但不产生 FsrsReviewEvent。
待评分结果不计入有效正确率，不写学习事件/掌握度/错题/FSRS，不完成或自动补强计划。
显式重新评分只读取已保存答案；成功后更新原 Attempt，并且仅补写此前待定题目的证据。
每次提交最多尝试评分 3 次（首次加 2 次重试）；`expected_revision` 使重试自身也可安全重放。
耗尽后保留待评分状态供后续复核，当前未实现人工评分工作台。0038 不回写历史零分记录。

| 实体 | 语义 |
|---|---|
| `Quiz` | AI 练习蓝图、所属用户/知识库和生成状态 |
| `Question` | 题干、题型、答案、解析、难度、知识点；可属于 Quiz，也可由 ResourceQuestion 引用 |
| `Attempt` | 普通测验中针对单题的真实响应和判分结果 |
| `MetacognitionPrediction` | 作答前可选的 1–5 级信心预测，绑定真实 Attempt；只用于确定性校准统计 |
| `ExplainBack` | 学生反讲原文、可选 question/Attempt 来源、rubric 版本、结构化质量分和降级状态；质量分默认 shadow，不作为掌握度或错题证据 |
| `ErrorItem` | 错题来源、错因、状态、核验状态、FSRS card、资源/作答关联；Quiz 错题可保存唯一 Attempt/信心快照 |
| `MasteryRecord` | 用户与知识点的当前 BKT 状态和置信度 |
| `MasteryLog` | 每次掌握度变化的旧值、新值、证据类型、证据 ID 和权重 |
| `FsrsReviewEvent` | 一次已核验复习的 py-fsrs ReviewLog、card 前后快照、评分和参数版本；以 ErrorItem UUID 作为业务卡身份 |
| `LearningEvent` | quiz/review/assessment 统一学习证据；保存题目 KC/难度快照和业务发生时间 |
| `FsrsParams` | 用户级、版本化的 21 参数 FSRS-6 拟合产物；默认 `shadow`，只有显式门槛通过后才可激活 |

`Question.quiz_id` 可空。资源题不创建隐藏 Quiz，也不能进入普通测验或教师组卷列表。

新生成的题卷在 `Question.source_meta_json.quiz_ordinal` 保存题序，题卷读取、教师导出和
重复确认按该序号返回。历史题目缺少序号时按题目 ID 稳定排序。

`MetacognitionPrediction` 与对应 `Attempt/Question/User` 同事务写入；1–5 映射为
`0.1/0.3/0.5/0.7/0.9`，Brier 误差和高信心答错率按查询窗口实时计算，不保存易过期聚合。
预测与 Explain-back 都是 observation-only 数据，不调用 BKT/FSRS，不写 `MasteryRecord`、
`MasteryLog`、`ErrorItem`、`LearnerInsight` 或报告。Explain-back 模型/JSON 失败时仍保存学生
原文和 `degraded=true` 的可重试反馈；额度异常继续使用统一 402/429 契约，不伪装成降级成功。

新复习在同一事务更新 `ErrorItem.fsrs_card_json`、写入 `fsrs_review_events` 和
`learning_events`；`(user_id, idempotency_key)` 防止相同复习请求二次推进。新 quiz Attempt
和最终 `verified` 的 assessment answer 各写一个统一事件。pending/未核验记录不写事件；历史
review 不从当前 card 猜测回填。两张事件表启用 FORCE RLS、用户删除级联、导出清单，并按
730 天事件留存任务清理；迁移 0022 不做历史回填。

迁移 0024 为 ErrorItem 增加可空的 Attempt/信心快照字段、检查约束和唯一
`source_attempt_id` 关联；没有可证明来源的历史行保持 NULL。迁移 0025 建立 `FsrsParams`，保存
21 个 FSRS-6 参数、拟合指标和 shadow/active/retired 状态；非 active 产物按 730 天留存规则清理。
迁移 0027 为 ExplainBack 增加可选来源、`rubric_version`、`score_json` 和 `quality_shadow`；
这些质量分仍是观察/shadow 数据，默认不展示数值，也不写 BKT/FSRS。

## 题目资料与真实作答

### LearningResource

保存题目来源的所有权、类型、标题、科目、年级、学期、原文件名、MIME、大小、对象 key、
哈希、页数、状态、检索策略和可选 `linked_kb_id`。

新建题目资料类型为 `exam_paper`、`mock_paper`、`workbook`、`worksheet`、`homework`、
`single_question` 或 `other`。`textbook/lecture/notes` 仅兼容历史参考资料，不进入题目识别。

### ResourceQuestion

连接资源与 `Question`，保存 ordinal、题号、章节、页码、原图区域、分值、兼容的整题识别
置信度和逐字段 `field_confidence_json`，以及 `pending/verified/rejected`。逐字段对象只允许
白名单字段，记录有界的 `confidence/source/warnings`；服务端依据关键字段和结构字段阈值计算
是否可确认。核验状态和学习证据会约束后续编辑。

### AssessmentAttempt 与 AssessmentAnswer

`AssessmentAttempt` 保存一次考试/作业/练习的学生、类型、日期、时长、总分和状态。状态只
能 `draft -> submitted -> graded`。`AssessmentAnswer` 保存资源题响应、分数、正确性、评分
状态和评语。

最终核验前不会产生掌握度或错题证据。核验后的错误答案通过
`AssessmentAnswer -> ErrorItem` 一对零或一关联保证幂等。

### ErrorImport

兼容错题录入草稿、原文件和识别任务。新导入题最终挂在 `LearningResource/ResourceQuestion`
上；旧隐藏 Quiz 由 0012 迁移转换，不再作为当前实现模式。

## 按知识点的结构化讲解

`kc_explanations`（0033）保存一份讲解的 block 数组与引用到的 chunk id，唯一键
`(tenant_id, kb_id, kc_id, band)` —— `band` 进键是因为讲法随"会不会"变（证据不足时
一律 `unobserved`）。`generator_version` 记录教学契约版本，`context_hash` 是
`KC 名 + 掌握档 + 参与生成的 chunk 原文` 的确定性指纹；两者任一不匹配即为过期，
读接口如实标记但仍返回内容。生成失败不写行，也不覆盖已有内容。

表随知识库/知识点 FK 级联删除，并纳入用户数据导出（由本人资料生成，属可携带范围）。

## 计划临时概念与正式知识点的分层

`plan_concepts`（0034）保存计划任务 `kc_names` 里**匹配不到正式知识点**的自然语言概念，
唯一键 `(plan_id, normalized_name)`，`ordinal` 记录它在计划里首次出现的顺序
（`created_at` 在同一事务批量插入时相同，排不出教学顺序）。0036 增加可空的 `kc_id`
锚点和索引；它只记录后续资料归并或用户确认的对应关系，不改变临时概念的证据语义。

分层的理由：计划里的概念不一定是稳定知识点、可能与之后 enrich 出来的 KC 重复、
其先修关系是模型猜测。因此这张表的 `kc_id` **只能作为可审计的可空显示锚点**，不存先修边，且不出现在
掌握度、BKT、证据、推荐、报告的任何路径上——那些一律只认 `knowledge_components`
外键（静态守卫见 `tests/unit/test_plan_concepts.py`，运行时验证见集成测试）。

`status` 为 `provisional | promoted | dismissed`。升级为正式 KC 只能经资料归并
（`KcNormalizer` 的别名/余弦归并）或用户确认，当前波次不自动升级；锚定本身不会把
`plan_concept` 变成掌握度证据。表随计划 FK 级联删除，锚点随 KC 删除自动置空。

## 计划、会话、画像和运营

| 实体 | 语义 |
|---|---|
| `Plan / PlanResource / PlanAdjustment` | 学习计划结构、稳定关联的知识库/网页资源和每次调整审计；`Plan.status` 为 `active/completed/archived`，数据库保证每个用户最多一个 active；0035 的 `plan_mode=course_bound/goal_only` 固化创建时的资料边界，`grounding_status=kb_grounded/web_assisted/unreferenced` 记录当前来源状态。`kb_id` 删除后可 SET NULL，因此不能再用它反推计划模式。课程计划只消费同一 KB 的正式资料、KC 与掌握度且禁止网页资源；只有目标起步计划可保存安全公开网页，其任务仅校准且临时概念不进证据链。任务在确认前由服务端生成稳定 UUID `task_id`，数组位置不是身份；`structure_json` 保留确认时的 `goal_analysis` 与定性 `skill_gaps` 快照 |
| `ChatSession / ChatMessage` | 可查询的会话展示历史 |
| `ChatAttachment` | 当前对话附件、提取文本和对象引用 |
| `LearnerInsight` | AI 提炼、用户可见可删的长期洞察 |
| `UserPreference` | 用户学习偏好和个性化开关 |
| `LearningReportSnapshot` | 报告快照与刷新状态 |
| `UsageLog` | 模型/功能/用户维度 token、成本、延迟和模式 |
| `UserModelCredential` | 0017 用户 DeepSeek 凭据的 AES-256-GCM 密文、nonce、版本和脱敏配置；不保存明文 |
| `TutorProblemDraft` | 0018 分级辅导的选页、待校对字段、确认快照、资源/题目安全 ID 与绑定 thread；不保存文件二进制/Base64/API Key |
| `MetacognitionPrediction / ExplainBack` | 0020 基础观察 + 0027 来源/rubric/质量 shadow 字段；730 天留存，随用户/Attempt 级联清理并进入数据导出 |
| `EvalRun` | 评估配置、语料/黄金集版本和指标 |
| `WalletAccount / WalletLedger / PaymentOrder` | 钱包、不可变流水和支付订单骨架 |

`0046` 增加 [PlanPublicationHead / PlanPublicationIntent](../apps/api/src/eduagents_api/models.py)：
Head 以 user_id 为主键保存最新确认 generation；Intent 以 plan_id 为主键保存用户/租户、
generation、thread_id、确认载荷/哈希、状态、次数、下次尝试和 claim_token/lease_until。
状态为 `pending/published/superseded/rejected/needs_confirmation`，正代际按用户唯一。
确认与任务检查点原子保存；新确认让旧 pending 失效，成功、取代或永久拒绝后清空载荷，
保留身份墓碑。Intent 不以 Plan 或 HarnessSession 为级联父项，删除正式计划或会话不能
复活旧确认；两表以 User 外键级联删除，均 FORCE RLS。内部跨租户扫描仅对 Intent 放行
SELECT，实际处理切回租户会话核验并更新。

[迁移](../alembic/versions/0046_plan_publication_intents.py)为历史正式 Plan 建立 generation=0
的 published 墓碑；无正式行的旧 completed 确认检查点回填 needs_confirmation，旧时间戳
不能推导用户确认顺序。发布 Worker 有限重试当前权限下的已确认载荷，不重跑模型。
降到0045会删除两张发布表并保留正式 Plan，但失去延迟发布顺序栅栏和自动恢复，必须先停新 API/Worker。

## 文件与外部状态

`user_model_credentials`（0017）按 `(user_id, provider)` 唯一。服务端环境变量提供 32 字节 AES-256-GCM 主密钥，AAD 绑定 `user_id/provider/key_version`；数据库仅保存密文、12 字节 nonce、版本、后四位和模型选择。用户删除时凭据按 FK CASCADE 删除；管理员只能通过安全聚合 API 看到 provider、启用状态和后四位。`UsageLog` 同时记录 `credential_source`、`provider` 和 `platform_billed_cost_cny`，用户 Key 成功调用的平台成本为 0，平台回退和视觉调用仍按平台规则计费。

对象存储保存知识库原件、题目资料、错题来源、聊天附件和导出包。数据库只保存对象 key 和
元数据。下载必须经过授权 API，不向客户端暴露任意对象 key。

`PendingCleanup` 是删除 outbox：数据库删除和清理任务同事务提交，Worker 重试清理向量库、
对象存储、Redis 和 checkpoint 外部状态。`done` 保留为旧行兼容字段；`last_attempt_at`、
`next_attempt_at`、`completed_at` 和 `locked_at/locked_by` 记录可恢复租约；`locked_by` 保存每次
claim 独有的随机 lease token，续租、成功和失败更新同时校验具体行 ID 与 token。失败信息只
保存有界脱敏的 `last_error_code/last_error_text`，`progress_json` 只保存阶段性状态。Worker
通过 `FOR UPDATE SKIP LOCKED` 领取任务，过期租约可恢复；对象删除失败不得先删除数据库事实
并伪装成功。

0047 复用 `PendingCleanup` 增加 `vector_build`（本次构建的精确向量ID）和 `doc_generation`
（已被替换的旧分块代际）；payload同时绑定backend/collection。消费前重新检查当前发布与job，
不会删除当前发布点，跨库/租户/文档删除继续使用既有清理类别。回滚先在冻结写入下执行
[Milvus清理脚本](../scripts/rollback_document_publication.py)，再降到0046；存在未完成上述任务
时迁移拒绝降级。脚本只处理当前配置chunk集合，独立答案缓存不受影响。

`TutorProblemDraft.resource_id` 复用 `LearningResource` 原件和对象存储；识别候选仅保存在
`recognized_questions_json`，用 `selected_question_index` 选中一道，不创建 `Question`、
`ResourceQuestion`、Quiz、Attempt 或错题。`confirmed` 后题干、选项、
已知条件、当前思路合成为 `confirmed_problem_text`，并绑定唯一 tutor thread；后续轮次不再读取
识别草稿或客户端题干。未确认草稿 24 小时后由内部清理任务删除，原件通过
`PendingCleanup(kind=object_prefix)` 幂等清理。草稿表随用户和资源级联删除，进入用户导出。

`eduagents_core.document_recognition` 是业务无关的 PDF 检查、逐页分类、渲染、平台视觉转写与
Markdown 规范化层。知识库把成功页转成带真实页码的 `Element/Chunk`；辅导再独立执行多题
结构化抽取和人工确认。共享层本身不创建 KnowledgeBase、TutorProblemDraft、Question、
ResourceQuestion、Quiz、Attempt、ErrorItem 或学习证据。

## 用户导出与注销

### 导出

`POST /api/account/export` 创建异步 ZIP。导出包含结构化数据、文档/上传 manifest，以及当前
可读取的题目资料和错题来源文件。外部对象缺失时记录 `available=false` 和错误原因，不阻断
其他数据导出。

当前 [导出白名单](../apps/worker/src/eduagents_worker/export.py)包含正式 Plan、HarnessSession 及
PlanPublicationHead/Intent 元数据；两张发布表在账号注销时按 User 外键级联清理。

### 注销

`DELETE /api/account` 重新验证密码后：

1. 删除个人知识库和用户行；
2. 通过外键级联删除个人学习、会话、题目资料、作答、错题、画像等关系数据；
3. `usage_log.user_id` 置空以保留去标识化成本审计；
4. 写入 tenant cleanup，由 Worker 清理向量、对象、缓存和 checkpoint。

删除语义的具体外键以 migration 为准；新增用户数据表必须同时进入导出、注销和隔离测试。

## 不可变与锁定规则

- 已提交 migration 不修改，只增加新 revision。
- pending 题和未核验作答不写学习状态。
- 提交后的学生响应不可覆盖；graded 为终态，仅相同语义重试幂等。
- 产生 FSRS、错题、作答或掌握度证据后，不允许静默改变题型、答案或知识点。
- 更换资源关联知识库只在无证据时允许，并事务性更新所有题目 `kc_ids`。
- 账务流水和掌握度日志属于审计数据，不通过普通更新接口改写。
