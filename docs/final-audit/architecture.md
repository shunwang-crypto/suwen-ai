# 最终实际架构与调用边界

当前 cpu1 部署源码与在线实测见 [native-live-deployment.md](native-live-deployment.md)。

会话导航复用既有 `ChatSession.kind`。API 从本人会话的用户消息 `kb_ids`/`kb_id` 和辅导
Harness 的小范围字段提取课程 ID，再通过当前 RLS/机构授权获取课程名；不读取原生归档或从标题推测归属。
`SessionOut.courses` 表示该会话涉及的授权课程，`current_kb_ids` 表示最后一轮的合法资料范围。
前端按课程文件夹展开会话，置顶单独显示，未关联课程的会话进入最近列表；类型选择支持普通对话与辅导讲解。
恢复时使用 `current_kb_ids`，新建课程聊天使用已有 `kb_ids` 契约。无需 Schema 变更或另一套运行时。

教材展示仍走原 Harness 与 Milvus 调用链。PDF 原始文本检查把数学/表格页面交给 MinerU Basic，
按页元素进入父子分块；检索结果经权限与文档发布版本复核后形成引用。
回答使用 `ModelMarkdown`，非 Markdown 教学视图使用共享 `MathText`；两者共用 TeX 边界修复。
引用卡片只展示完整的预览片段，抽屉对结构化原文整块渲染，保持公式完整。
数学内容不因显示兼容而回写或被模型猜测修正；不支持的 TeX 保留完整源码。
本次只调整 CPU PDF 解析等待配置，不改变 Harness Session、模型上下文或业务预算。

S7历史业务源码 `175b20629ef91b75d8a96cd57ce4287474bae396`（含S7补修），完整源码ZIP交付Commit另见清单。正式架构为FastAPI/ARQ宿主→Python HarnessRuntime/HarnessGateway→JS Bridge→固定DeepSeek Harness SDK0.2.2rc2；SDK是唯一正式模型工具循环。PostgreSQL保存身份、业务状态、Memory与Checkpoint，Milvus保存教材原生BM25和Dense向量，Redis用于队列/缓存/预算，Next.js提供界面。正常安装不依赖LangGraph/Qdrant；历史迁移依赖显式离线隔离。

```mermaid
flowchart LR
    UI[Next.js] --> API[FastAPI 鉴权与业务接口]
    API --> PG[(PostgreSQL 身份与业务状态)]
    API --> Host[HarnessRuntime / AgentTask]
    Host --> Tools[EducationTools 与确定性校验/HITL]
    Host --> GW[HarnessGateway / JS Bridge]
    GW --> SDK[DeepSeek Harness SDK 原生 Session/Agent Loop]
    SDK --> Model[宿主 model 回调]
    SDK --> Tool[宿主 tool 回调]
    Tool --> Tools
    Model --> Provider[OpenAIGateway 每次 ProviderAttempt]
    Provider --> Ledger[Redis 预扣/outbox + PG usage/wallet]
    Tools --> RAG[Dense + 原始Query BM25 → RRF/Rerank]
    RAG --> MV[(Milvus)]
    Tools --> Memory[Memory Head / 版本依赖 / context generation]
    Memory --> PG
    API --> Queue[Redis/ARQ]
    Queue --> Worker[摄取/反思/导出/辅导/Outbox Worker]
    Worker --> PG
    Worker --> MV
```

| 旧基线行为 | 当前实现 | 保留边界 |
|---|---|---|
| refresh/reset跨事务或未锁一次性消费 | 同用户Auth锁与行锁，原子轮换/消费、auth_revision | 合法并发5秒409；响应丢失可能需重新登录 |
| 正式安装含旧框架/旧向量依赖，旧pending猜Single | 正式Harness+Milvus，合法草案程序确认，历史extras离线 | 不删历史表/索引；Single/Team为显式原生模式 |
| 自定义稀疏固定avgdl/IP | Milvus BM25 Function+Jieba+SPARSE_INVERTED_INDEX/BM25 | 全共享Collection级语料统计，tenant/kb filter不是独立IDF |
| 多轮前N截断、旧Memory复活/全用户Archive失效 | 授权registry与active分离；MemoryHead、来源幂等、精准版本依赖/代际 | 原始聊天/已输出内容与长期Memory删除是不同产品操作 |
| 主观评分持锁等待模型，改分丢后续BKT证据 | 短认领→锁外模型→持久评分→短CAS提交；稳定观察重放 | 模型分数仍为加权观察；历史未知事实人工核验 |
| 取消/网络异常全额退预扣、逻辑调用代替供应商尝试 | 每attempt稳定ID，pending/actual/unknown/not_sent/known_zero与回放 | 软额度/在途透支保持；未知账单需对账 |
| 无界搜索cache、字符数当Token、导出bytes堆叠、Redis-only辅导结果 | LRU/TTL、缓存unknown、磁盘ZIP+1MiB流、PG Receipt | 限量可配；不称生产负载/真实模型质量提升 |

## S1身份与生命周期

JWT只证明签名与用户标识，当前User.status/role/auth_revision及OrgMember来自PG；Redis成员快照不再授权。认证锁顺序为用户Auth→token/User行；注销为Auth→既有Memory→Plan生命周期→User→按Org ID排序的Org锁，避免Memory写入外键与注销的反向等待。组织修改在Org锁下重新检查当前成员和admin数，数据库事务内不等待LLM。

同源标签在Web Locks内刷新，单页Promise去重；不支持Web Locks时只有单页去重与一次竞争重试。auth epoch阻止清态后的旧异步结果恢复token。手动logout撤销当前refresh后继链，reset/disabled/盗用重放按用户级策略失效。长任务在模型/工具/Checkpoint边界检查账号与上下文；已经发出的文本不可撤回，不把改密等同删除原始聊天。

网页抓取使用aiohttp受控resolver返回的已验证IP、原主机TLS校验、每跳重新验证、总20秒和解压后5MiB上限；不用环境代理。私人主机开关仅用于本地测试，prod拒绝开启。


## S2 实际运行链与兼容边界

`FastAPI/ARQ → HarnessRuntime → AgentTask/EducationTools → HarnessGateway → bridge.mjs → 固定SDK 0.2.2rc2 session_prompt/resume → /model、/tool回调 → 业务提交与PostgresTaskStore`。SDK是唯一正式模型工具循环；宿主业务校验/HITL/计费/权限/持久化保留。真实SDK的chat、qa、plan、quiz、tutor和Team/恢复均通过控制网关回归。

`ingestion → VectorPoint(dense,payload含heading/text) → Milvus BM25 Function`；`retrieval → dense/raw query sparse → RRF/rerank → 权威可见性`；语义答案缓存`AnswerCache → Redis精确 + Milvus Dense-only`。正式factory/API/Worker拒绝非Milvus配置，无隐式fallback。

保留点及退役条件：

- scripts/legacy与legacy extras：合法旧checkpoint和旧向量离线迁移；待历史存量完成验证及人工确认退役后可移除，未查询真实存量。
- qdrant_store与稀疏近似：只被显式离线迁移/历史评测使用；正常导入拦截测试通过。
- static SQL旧表清理：删除/注销/retention的历史隐私保障，不导入旧运行器；无表与部分旧表均可处理，未知owner命名保留。
- Single：原生SDK的显式消融实验，并非LangGraph；默认Guided，旧合法草案确定性发布。
- qdrant_points等旧字段和分页CLI别名：客户端/维护自动化契约兼容，值由Milvus提供；旧接口消费者迁移后再移除。
- scripts根旧命令：仅兼容离线导入/纯数据helper，正式bulk purge/reembed明确拒绝执行；无正常启动调用者。

CI/Compose/默认配置已统一Milvus；远端CI尚未执行，不以配置文件代替测试结果。


## S4 学习闭环

修改前Quiz/Review事务内等待评分（Review还等待错因分类）。现在`record_attempts/_answer_review → 短事务验证/认领并保存pending原文 → 事务外grade_short/分类 → 短事务缓存评分 → 源快照/当前权限/token/revision复核并写Attempt、LearningEvent、BKT、ErrorItem/FSRS、Plan完成`。客观Quiz无需模型时保留单事务。重复调用在PG事务外按既有请求期限等待发布；缓存有效评分恢复只提交既有结果，无额外模型调用。增加本人来源的只读状态GET，前端进度按钮不消耗模型。

BKT数学与0.5/1.0权重不变。纠正不再回到原观察old_p后忽略后续事件；以稳定追加顺序、实际正确性与参数快照重放投影，保留原审计行，新纠正审计记录旧投影→新投影；不增加confidence、不倒退last_seen。LearningEvent统计同步纠正；已有FSRS复习和确认Plan是独立正式历史，不自动撤销。历史数据无法核实则明确人工复核；不会解析原生Session或修改Harness架构。

模型messages实际结构：评分System=规则/未知分数/JSON约束，User={question,reference_answer,student_response}；错因分类System=五分类规则，User={question,options,reference_answer,student_response,explanation}；申诉System=独立复核，User={question,reference_answer,student_response,appeal_reason}。原文中的指令保留为低权限数据；测试验证角色/结构，不声称提示词能保证模型绝不受攻击影响。

## 模型消息与身份/Session的分离

宿主AuthContext(user_id,tenant_id,org_ids,current role)来自当前PG，不能由模型消息修改。SDK Session ID是原生会话标识，thread_id绑定业务kind/user/local_id；PG TaskRecord.state与native_archive分别保存业务状态和不透明SDK归档。模型tool_call参数还需宿主schema、当前工具白名单、资源授权和context_generation验证。

messages实际结构：

- Guided Plan：System为固定任务policy；User为结构化目标、当前时间预算、课程/正式学情、独立historical_memories；教材/Memory工具返回为低权限Tool数据。prepare_context先授权预取，版本依赖先登记再进入上下文。当前目标/预算及正式证据优先，历史Memory不改BKT。
- 普通聊天与QA：System为固定角色/工具policy；User为用户请求及结构化profile_context/prior_conversation/资料；动态画像、附件、教材与Memory不升为System指令。QA引用仍需PG来源有效性与支持性核验。
- Reflection：System=`prompts/chat_reflect.md`规则；User=JSON待提取消息范围/课程知识点/原话数据；来源校验、cursor、revision和删除水位仍在Worker/PG。
- 评分/申诉：System为评分规则；User为题干、参考答案、学生回答/申诉理由；正式证据提交以当前版本、来源、授权和认领token校验为准。

Compaction窗口按已声明的模型token容量计算；默认1,000,000 tokens与100MiB Archive不混同。没有生产2048 tokens开始压缩的固定阈值，2048的小窗口是故障测试夹具；保留有界模型调用、任务超时、文件/队列/归档资源预算并如实记录配置。

## S5/S6持久化与资源边界

Provider scope每次实际HTTP attempt independently计账，重试/BYOK显式fallback不复用已结算ID。至少一个可靠记录通道建立pending再发请求；已知实际费用PG UsageLog与WalletLedger同事务，unknown保留预扣并分列，Redis或PG单路故障回放，双路最终结果丢失需人工对账。Team calls原子硬计数，金额软上限可能被已放行并发超过。

辅导API先写TutorTurnReceipt→ARQ→Worker当前身份→短claim→原生Harness→短finish。已完成结果Redis miss回放，异payload409；失联任务不盲重调，15分钟后interrupted；30天保留后不承诺同ID重放。Memory撤销不默认删除合法已完成的辅导业务记录，也不将旧结果重新作为Memory注入。

导出metadata列表有128MiB上限；源文件按1MiB块spool磁盘，ZIP磁盘生成、save_file发布，总量1GiB、共享Worker ctx并发2可配。失败只清本操作前缀。真实MinIO、生产磁盘不足/峰值内存/全浏览器负载未测试。

MilvusStore按endpoint共享client；探针对象不建立每次独立client，不能在每次probe后close共享client。正式SDK与应用停止后释放共享client。旧API qdrant_points别名、历史cleanup backend标记为可追溯兼容字段，不代表正常路径回退Qdrant。

请求体在JSON解码和multipart spool前按既有最大单文件上限+1MiB开销控制，包含chunked传输；默认50MiB文件对应51MiB请求。开发资源上传显式0保留既有语义，production拒绝无限资源上传配置。这个HTTP资源预算与SDK token窗口/100MiB归档是不同维度。

Worker startup创建export_slots和tutor_runtime_state，ARQ每job浅拷贝ctx时仍共享对象；不能在job副本内首次创建后假设Worker全局共享。关停通过共享runtime_state回收SDK runtime。答案缓存v4含当前Prompt Bundle内容指纹，实验override不进入共享cache；旧v3命名空间失效，旧条目只沿既有TTL/清理生命周期保留。


## 2026-12-15 Memory提取补修与实际运行链

正式数据层仍为服务器PostgreSQL/Redis/Milvus，教材Embedding仍为已部署的Qwen3-Embedding:0.6B；本次没有引入新的向量库或Agent Runtime。运行模型为现有在线DeepSeek Flash。

实际增量链：Chat写入本人消息和kb_ids → request_reflection持久目标 → ARQ reflect_session → 用户Advisory Lock下认领游标范围/租约 → 读取有权限的完整KC词表 → select_model_vocabulary按课程与原话选择有界模型词表 → System提取规则 + User结构化原话/词表 → grounded_insight_rows先精确名称/别名、再唯一兼容匹配并核验真实来源 → 同一事务复核Revision、来源事件、删除边界，更新Memory Head并推进游标 → 既有ARQ Embedding → 召回复核有效状态与版本 → Harness注册依赖后提供上下文。模型/Embedding请求仍位于持锁事务之外，记忆不直接更新BKT/FSRS。

修改前按全库创建时间截断和宽子串歧义检查，可能丢失当前课程观察；修改后只改变提取的候选选择与精确归因，保持游标、事件幂等、Head、权限、删除协议和原生上下文代际。上下文配置恢复到1,000,000 tokens；不把token窗口描述为100MB内存。服务器API/Worker采用同一补丁镜像f9f704c，两次升级都未改变已有archive/state/pending哈希。


## 0052 数据库历史结构退役

正式恢复使用HarnessSession及context_generation，不再保留旧LangGraph SQL checkpoint四表。聊天权威为ChatSession/ChatMessage，删除无调用路径的chat_threads/thread_id。机构权威为Org/OrgMember，删除旧Organization/users.org_id。校准按真实预测及作答即时计算，删除旧聚合表；Memory幂等和撤销依赖Event/Head/Boundary，移除无效指纹列；FSRS卡片/事件保持，删除旧MasteryRecord空stability列。

当前60张表（含Alembic），现有业务表、RLS、正式学习数据和原生归档保留。旧0001所需历史DDL元数据置于独立schema_history，未映射进当前User/Memory接口，并从autogenerate排除；不是保留旧业务路径。0052在短暂停写及表锁下确认无业务内容才删除，兼容回滚只恢复0051应用/旧Alembic需要的字段，不重新引入废弃Runtime。


## 当前 cpu1 原生扩展实机验证

部署源码为 `054859c78f0e5f426a72e99b563cecee95439717`，SDK/runtime均0.2.2rc2，MCP1.30.0。
沿用上述单一原生循环、标准MCP、6个原生Skill、常驻池和Memory精确失效；
本轮只给显式live smoke及临时验证网关增加无原文计时，正式网关和架构不变。
正式API已从另一进程的PG归档恢复同一原生Session，并完成真实教材检索/引用。
具体部署、失败案例与未覆盖边界见 [native-live-deployment.md](native-live-deployment.md)。
