# 架构说明

S0基线：FastAPI/ARQ宿主调用Python HarnessGateway与JS Bridge，固定DeepSeek Harness SDK管理原生会话/模型工具循环；PostgreSQL保留业务状态及checkpoint，Milvus主链路，Redis调度与额度。正式依赖仍有Qdrant，主CI安装LangGraph历史extra。完整实际调用图与兼容保留清单将在S2及S7核验后填充，不把当前盘点写成已退役。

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
