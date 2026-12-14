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
