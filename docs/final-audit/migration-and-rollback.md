# 迁移与回滚

S0基线Alembic唯一head0047。既有0044—0047包含Memory生命周期、原生上下文代际、Plan发布意图和Document发布代际。任何新变更采用新迁移，不改写已发布迁移。生产/历史数据库存量未查询，未执行生产迁移或删除旧表、用户数据、索引。后续只对隔离临时数据库验证升级/回退；真实旧库退役仅交付方案。

## S1：0048

新增User.auth_revision、RefreshToken.revoked_at/revocation_reason及rotated_from索引，不改写0047或更早迁移，不删User/token行。已有active用户代际1兼容无ar旧JWT；已有disabled用户代际至少2，防止解封恢复旧凭据。正常轮换、手动logout、reset、disabled及盗用replay分开记录，不储存后继明文。

隔离临时PG中 `0048→0047→0048→0047→head` 验证通过（1 passed，8.05秒），ID及token hash保留。尚未执行生产升级。生产升级需评估索引/DDL锁及短暂停止认证写入；回退需停新代码并按逆序处理。回退后旧代码不识别auth_revision，必须由运营安全轮换JWT签名密钥并重新登录，不能把旧凭据重新有效称为安全回滚；本任务不自动改密钥或执行生产降级。


## S2：正式依赖退役与历史数据

不新增/改写数据库迁移，不删旧表。新安装仅安装core/api/worker正式依赖，Milvus原生BM25负责教材索引、独立Dense-only集合负责语义答案缓存。原Qdrant客户端仅在core[legacy-vector]中，原LangGraph依赖仅在core[legacy-migration]中；安装前需明确离线用途。主CI不安装extras。

未知生产旧数据存量未读取，状态为未验证。历史checkpoint恢复使用`python -m scripts.legacy.migrate_legacy_harness`，需冻结API/Worker、备份并安装历史extra；只迁移合法owner的业务state/pending，不执行旧图、不改原生Session文件、不覆盖新会话、不删除旧数据。隔离PG真实旧checkpoint导入/幂等/RLS/升级回退均已通过，详见S2测试报告。正常会话删除与注销只定向清理实际存在的已分类旧行；未知命名保守保留，schema metadata保留。

旧计划已有合法pending使用程序确认发布，保留Prompt Bundle与草案；未知旧原生归档重建公开新Session，保留业务state。Single为显式实验，Team为显式可选；正常不根据archive/pending猜测Single。已完成计划不重新激活，重复确认/保存失败重试保留零模型调用。

旧向量迁移仅离线工具可读取Qdrant，正式修复/漂移/诊断使用Milvus并要求显式只读目标；正常入口禁用全量purge和Qdrant reembed。旧Milvus→新BM25仍使用版本化新集合、同模型Dense复用和冻结写入方案（见development）；生产尚未执行，旧索引保留。回滚需停写入，恢复原应用Commit及配置，验证切换期间新增/删除/重建差异并追平；禁止只改backend却忽略数据差异。回到旧Qdrant程序必须显式回退代码版本，当前正式版本不接受旧backend。


## S3：既有迁移验收

隔离临时PG执行0041/0042、Memory生命周期与Document发布代际的4项迁移升级/回退测试通过，不改写旧迁移。原生Memory依赖与context_generation历史归档采用保守重建；合法待确认业务state、Plan ID和Prompt Bundle保留，已输出聊天不承诺物理抹除。原Milvus→新BM25迁移/当前数据回滚、答案缓存不误迁移已在S2真实Milvus新环境通过；生产仍未执行。全教材质量复测缺完整冻结输入，不能据此授权退役旧索引。


## S4：0049评分与BKT观察

新增AssessmentSubmission.grading_context/grading_claim_token/grading_claimed_at；grading_context保存合法来源快照与已完成provider评分，用于有限重试和证据事务恢复，不新增队列或另一套Agent执行框架。新增MasteryLog.event_order Identity、is_correct、params_json。新观察记录实际结果与BKT参数，Identity记录稳定追加顺序；升级不编造旧观察真假/参数，旧行保留NULL/{}；旧非歧义状态转移可核验，未知顺序/结果返回409人工复核。

0049用ADD COLUMN IF NOT EXISTS适应当前0001 metadata新安装，明确给edu_app授予Identity Sequence的USAGE/SELECT。隔离PG测试0049→0048→0049→0048→head，保留submission/request答案、MasteryLog行与RLS；新低权限角色可使用Sequence。1项迁移与12项竞态合计13 passed，12.67秒。生产尚未执行。

旧库升级需先备份并冻结评分/证据写入，核对DDL锁时长、角色与旧pending状态，再部署新代码；旧pending没有完整题目快照，首次显式重试只能建立当前版本边界，不声称能验证它从未被编辑。建议回退应用代码而保留新增列，旧代码忽略它们，避免丢失已缓存评分与参数快照。Alembic downgrade会移除新增元数据，虽不删作答/证据行，也必须另行授权并处理pending认领及模型费用；本任务只在临时库执行。退役源数据或生产清库均未执行。

评分认领15分钟是崩溃恢复租约，不是执行/上下文硬限；过期Owner仍需token/revision CAS，认领被替换后拒绝旧结果。数据库结果缓存失败/供应商响应丢失不保证零重复调用，S5继续验收费用未知状态。长期保存范围沿用AssessmentSubmission/正式审计的现有留存，账号注销级联清理新增列；单条Memory撤销不删除原始作答和聊天历史。

## S5：0050费用状态

0050在usage_log添加usage_status（历史默认legacy，不伪造真实状态）和provider_attempt_number。隔离PG已升级/回退（10项中的迁移用例）；生产未执行。部署先升级DB再发布API/Worker；回退先停新Worker/API并保留pending/unknown对账记录，再回退应用。Schema downgrade会丢失新增状态列，应先备份授权的对账元数据，不自动对生产执行。已知用量/钱包同事务；Redis/PG单路故障能回放，双路同时丢失最终用量需人工对账。

## S6：0051辅导轮次持久化

新增tutor_turn_receipts，主键(user_id,turn_id)、tenant_id、thread_local_id、fingerprint、status、claim_token、started_at、result和created_at；User删除级联，FORCE RLS，业务显式校验user/tenant。accept/claim/finish为短事务，用户Auth advisory lock串行，LLM不在持锁事务。Redis miss回退PG，完成同ID同payload零模型重放，异payload409。运行中重复返回pending，失联15min标interrupted，不能把未知供应商结果当安全重试；用户需发新turn。自动retention30天，此后同ID不再保证历史重放。会话删除清本thread receipt，账号删除级联。

0051隔离PG升级/回退、真实低权限RLS通过（1项，10.56s）。生产未执行。部署先升级DB再发布API/Worker；回滚优先回退应用并保留receipt表，恢复旧程序后Redis-only轮次的重复风险重新存在。降级Schema会删除receipt（不是旧聊天/教材），需冻结辅导任务并另行备份/授权，任务默认不执行。

新增导出上限可配置：metadata128MiB、总量1GiB、共享Worker ctx并发2；超限不发布不完整归档，来源不删。只清本操作临时目录与对象前缀，不默认备份旧Archive。真实MinIO/生产存量/生产磁盘不足恢复未验证。

## S7新增兼容与可执行回退

S7无新增Schema，head仍0051。缓存命名空间v4含Prompt内容指纹，旧v3失效；旧条目沿已有TTL/清理保留，不删除旧Collection或永久备份Archive。Worker启动初始化共享资源、ASGI请求体限量均为应用层。

本轮没有部署生产，无需实际执行生产回滚。可重复执行已验证的隔离回退命令：

```bash
EDUAGENTS_TEST_MILVUS_URI=http://127.0.0.1:19530 make test-migration TEST='tests/integration/test_migration_*.py'
```

命令创建一次性eduagents_test_*数据库，使用真实低权限应用角色，28项验证含0048/0049/0050/0051升级/回退及业务ID保留。对生产不能套用测试假凭据或直接降级。新环境执行make install、授权的Alembic upgrade head后部署；正式安装无LangGraph/Qdrant，历史extra只在离线维护环境。

本地代码回退可用独立worktree，不清理当前用户修改：`git worktree add ../suwen-rollback-review <已核对的Commit>`；这只创建代码检查目录，不启动服务、不改用户数据。生产回退需先冻结对应API/Worker写入，备份经授权的业务数据与配置，优先保留新增列/Receipt和最新安全补丁；直接退回S1之前会重新引入认证竞态。退回缓存v4之前必须保持共享缓存关闭或获批定向失效旧命名空间，不能把旧潜在个性化条目重新开放。

旧Milvus→BM25生产迁移尚未执行。可执行版本化迁移/receipt/增量差异与IP回退步骤见development的Milvus迁移章节；先停写、复制同模型Dense并验证ID/归属/数量/检索，旧集合保持只读，切配置前不能删除。切换后有新增/删除/重建时需可靠追平再回切；本任务没有为生产冻结写入或删除数据。

历史Qdrant backend的Outbox在正式Worker拒绝并保留失败记录，须获批离线extra处理真实存量；不能直接改done。旧Checkpoint只迁移合法owner的业务state/pending；未知原生Archive通过公开新Session保守恢复，未实现或声称不透明日志解析。单条Memory撤销、删除聊天、关闭个性化分别遵循现有产品语义；已输出内容/已下载导出/外部供应商/WAL备份不是同步擦除范围。


## 0052：按用户授权退役空历史结构

本轮用户明确允许删除不需要的表、列。服务器使用PG管理员连接绕过RLS核对存量：organizations/chat_threads/metacognition_calibrations/checkpoints/checkpoint_blobs/checkpoint_writes均0行，checkpoint_migrations仅10条整数版本号；users.org_id、chat_messages.thread_id、mastery_records.stability均NULL，learner_memory_policies.blocked_fingerprints均空。当前Org/OrgMember、正式Plan发布表、FSRS表、Memory Head/Receipt/Boundary、原生Harness表仍有业务路径，全部保留。

新迁移 [0052](../../alembic/versions/0052_retire_unused_schema.py) 不改写旧迁移。以5秒lock_timeout、30秒statement_timeout取得相关表ACCESS EXCLUSIVE锁，再在同一事务检查所有待删结构；row_security=off使受FORCE RLS约束的错误角色明确失败，不能把隐藏数据当空。任一历史业务行或有效旧列值中止整个迁移；checkpoint版本表只接受单列整数v。先删除入向FK列，再DROP TABLE；没有CASCADE或自动清空业务行。

执行前暂停API/Worker；新镜像升级完成后，两者同时使用8d45b6f，ready=ok。最终0051→0052前后59张保留业务表的数据哈希全部一致，22条Harness archive/state/pending哈希一致，唯一用户、1个机构、34份教材、5717条Chunk、56条聊天消息、现有Plan、记忆和正式作答均保持。表总数67→60，Alembic版本表保留。没有备份或删除历史用户内容，没有调用付费模型。临时管理员env文件在部署finally中删除，管理员凭据不写入运行配置。

`schema_history.py`只保留0001所需的unmapped organizations/Users.org_id历史DDL元数据，避免改写0001；User当前映射和查询没有org_id，autogenerate排除migration_only对象。0014以后已被Source Event、Head和Boundary替代的blocked_fingerprints，从当前ORM及revise_memory旧赋空逻辑移除。FSRS真正的卡片与事件稳定性字段未删除。

可执行业务回滚：暂停API/Worker，使用0052镜像与管理员连接执行`python -m alembic downgrade 0051`，再恢复`suwen-ai-backend:f9f704c`并检查ready。downgrade恢复旧应用/旧Alembic所需的空organizations、users.org_id FK和空blocked_fingerprints；不重新建立外部SDK或旧原型留下的6张表及两个无映射列。需要离线旧LangGraph时应使用其官方setup初始化，当前正式项目不恢复旧Runtime，也不构造native Session归档。回滚不恢复已经退役的版本号metadata，没有历史业务内容被删除。独立PG升级/拒绝/并发/回退测试7项通过。

首次部署在已通过数据/会话校验后，验证脚本误解析SQL NULL结果而报错，自动回退0051并恢复f9f704c；回退按上述业务兼容语义不重建外部旧表。修正空结果解析后再次完成0052。最终保留表行数也与第一次管理员审查全部一致，不把该脚本失败当作生产业务缺陷或省略记录。


## 原生 MCP / Skill 新版本的 cpu1 应用发布

已部署源码 `054859c78f0e5f426a72e99b563cecee95439717`，API/Worker/Web镜像标签均054859c78f0e。
本轮无Schema迁移、向量迁移、历史数据删除或重编码；先独立18001端口实测，再切换正式18000/13000。
原有12组业务表、23条原生会话archive/state/pending哈希一致。旧镜像与旧runtime.env保留，
回滚使用旧release的compose与发布回执compose.rollback.json，不降级数据库。
完整命令及新扩展归档回退未演练的边界见 [native-live-deployment.md](native-live-deployment.md)。
