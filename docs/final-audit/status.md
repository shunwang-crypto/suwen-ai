# 最终整改状态

执行日期：2026-12-14（Asia/Shanghai）。基线分支 course-learning，HEAD 1ad72c60b56990866fe2bad551cf82c249ff9e80，开始时工作区干净。严格按 S0→S7 执行，不使用子智能体，不执行真实付费调用、生产迁移或历史数据删除。

审查输入完整读取：/home/shunw/最终修改/suwen_final_audit.md 与 suwen_final_codex_prompt.md。审查行号仅作线索。S0 不修改业务代码。已有整改记录见 eval/results/suwen-batch-reliability-20261214.json；其中的历史通过结果与本次新运行分开记录。

协同说明（用户已确认分工）：另一侧智能体仅对本仓库做只读审查，不在 S4—S6 期间修改仓库业务代码或运行重型并发集成测试，在 `/home/shunw/最终修改/audit-staging/` 并行编写完整深度的 `L01—L34` 源码学习链路草稿（`learning-index-draft.md`）与 `E01—E05`、`F01—F13` 独立交叉审查（`peripheral-cross-audit.md`）。Codex 正常按序完成 S4→S5→S6 代码与测试；进入 S7 时可直接读取 `/home/shunw/最终修改/audit-staging/` 中的现成草稿校准最终 Commit 与行号后合入 `docs/final-audit/learning-index.md`，避免从零重写全部 34 条链路。

## 阶段

| 阶段 | 状态 | 证据 / Commit |
|---|---|---|
| S0 | 已完成 | 静态检查退出0；1116 passed、12 skipped；文档检查器5测试通过；基线无失败 |
| S1 | 已完成 | 23项认证/生命周期、57项边界、34项出网/生产、38项外围、1项迁移、4项Web通过；详见test-report |
| S2 | 已完成 | 正式新环境49项SDK/Milvus、17项PG回归；24项阶段回归；18项诊断；7项离线兼容；静态检查通过 |
| S3 | 已完成 | 155单元、76集成、4迁移、22合成Memory及真实Milvus完整qrels通过；教材全量同口径评测阻塞 |
| S4 | 已完成 | 84项学习回归、141项单元、13项迁移/竞态、25项缓存恢复、11项ID回归、3项Web通过；0049仅隔离PG验证 |
| S5 | 未开始 | 网关与计费 |
| S6 | 未开始 | 资源与外围 |
| S7 | 未开始 | 最终回归、学习链路与源码ZIP |

## 编号矩阵

未验证不等于缺陷；既有修改只在测试证据确认后更改状态。每阶段更新证据、修改、测试和提交。

| ID | 原问题 / 检查范围 | 最新证据与状态说明 | 状态 | 实际修改 | 测试 | Commit / 剩余边界 |
|---|---|---|---|---|---|---|
| H01 | `packages/core/pyproject.toml:33` legacy-migration 包含 LangGraph；`.github/workflows/ci.yml:58` 安装该 extra；`scripts/migrate_legacy_harness.py:54` 导入 AsyncPostgresSaver；`A/routers/chat_sessions.py:125+`、`W/purge.py`、`W/retention.py`、`scripts/purge_runtime_data.py` 存在旧检查点清理；`tests/integration/test_migration_0039.py` 使用旧框架；`docs/development.md` 有迁移说明。 | 正式API/Worker/主CI不安装或导入LangGraph；旧迁移与测试隔离，静态SQL支持缺表/部分旧表 | 已修复且验证 | 历史extras/scripts/tests隔离；定向清理helper/Retention | 真实PG清理、旧归档/RLS迁移6项、新环境17项 | ffc13cb；旧库真实存量未读取，不删旧表；离线迁移需冻结并获授权 |
| H02 | `C/harness/task.py:121–131` 在缺少 _architecture 时依据旧 archive/pending 选择 single；`C/config.py:170` 正式默认 guided；`tests/unit/test_guided_plan.py:266` 有 legacy checkpoint 兼容测试；旧 `submit_plan_draft` / `publish_plan` 与 Guided `submit_learning_activities` 并存。 | 默认Guided；旧合法pending由程序确认发布，Prompt Bundle保留，无隐式Single猜测 | 已修复且验证 | AgentTask.run历史草案分支；未知旧archive新Session | 37项计划/SDK与24项PG回归；旧确认零模型调用 | ffc13cb；Single仍为显式原生SDK实验；Team显式启用且保留审查 |
| H03 | `C/config.py:445` 默认 Qdrant；`C/vectorstore/qdrant_store.py`、`vectorstore/__init__.py`、依赖及 `scripts/reembed_ollama.py`、`repair_missing_vectors.py`、`diagnose_pending_cleanup.py`、`purge_runtime_data.py`、`migrate_qdrant_to_milvus.py` 保留旧后端。 | 正式factory/cache/readiness/运维均使用Milvus；没有Qdrant fallback | 已修复且验证 | qdrant-client移至legacy-vector；正式repair/drift/diagnostic；cache移除旧分支 | 14项真实cache、49项新环境含11项原生BM25、1项离线Qdrant→Milvus | ffc13cb；生产数据未迁移/删除；旧索引保留，完整语料评测见S3/S7 |
| H04 | 原生接入存在宿主业务层与 SDK 两层，不能仅通过文件名识别重复执行器。 | Python→Bridge→固定SDK为唯一正式模型工具循环；业务HITL/校验/状态保留 | 已修复且验证 | 验证已有原生架构；仅删除隐式旧计划执行入口 | 新环境49项包含chat/qa/plan/quiz/tutor/恢复；协作真实SDK回归 | ffc13cb；控制模型证明运行机制，不能证明真实模型质量 |
| H05 | 全仓仍可能有过期注释、配置别名、脚本、历史文档、测试与依赖；本项为审查任务，不是全部已确认死代码。 | CI/Compose/config模板/运维/README及维护文档与正式Harness+Milvus对应 | 已修复且验证 | 清理失效后端注释；旧命令只提供离线兼容，bulk操作正式入口拒绝 | 新环境静态/Ruff/compile/docs/pip check、依赖拦截及定向回归 | ffc13cb；API qdrant_points与旧分页参数保留别名；每个兼容点见architecture |
| A01 | `A/routers/auth.py:405–437`：refresh 查询旧令牌未加行锁，撤销旧令牌和 `_issue_refresh()`（130–142）的新令牌插入分属两事务。并发刷新可能各自看到未撤销状态；中途失败可能没有新令牌；重放全家撤销与新令牌发放存在交错。 | 认证轮换已复现双后继；同用户Auth锁+旧token行锁，同事务消费/签发；五秒竞争409，窗口外重放持久撤销。 | 已修复且验证 | auth_lifecycle.py；routers/auth.py；Web同源锁与auth epoch。 | test_final_security.py与auth/password回归23 passed；Web4 passed。 | S1提交；响应丢失不能凭旧明文取回后继；无新cookie时需重新登录。 |
| A02 | `A/routers/auth.py:566–583`：reset token 查询未锁定，检查未使用后更新密码/used_at；一次性令牌可能在并发中被两次接受。`A/deps.py:121–140` 仅检查 jti 黑名单、账号状态和成员关系，旧 access token 不因单纯吊销 refresh token 自动失效。 | reset并发重复消费及旧access仍有效已复现；当前User状态/角色/auth_revision是权威。 | 已修复且验证 | 新0048；reset同用户锁原子消费；封禁递增代际，解封需重新登录。 | 23项认证/生命周期及57项边界通过；0048迁移1 passed。 | S1提交；合法已接受业务状态保留；已发出的输出不可撤回；不声称删除全部会话历史。 |
| A03 | `A/routers/orgs.py:197–203,219–235`：删除/退出先统计 admin 数量，再删除成员，未见 org 级互斥。同一机构两名管理员同时退出/被删除可能失去最后管理员。`A/deps.py:58–91` 成员缓存先读 PG 后写 Redis，撤销与旧读回填可能交错。 | 真实PG证明原成员变更忽略Org行锁；旧Redis成员快照可重新授权。 | 已修复且验证 | Org行锁内重核成员/admin数；组织创建/加入/退出/删除与账号注销同锁顺序；授权读PG。 | test_final_security两管理员/Redis缓存；57项边界通过。 | S1提交；允许最后一名成员退出留空机构；有其他成员时最后admin不可退出/注销。 |
| A04 | `C/parsing/web.py:16–18,92–132,186–211` 已注释 DNS rebinding 残余风险；`client.get()` 完整读取响应后才检查 5MB，大小限制不能防止读入巨量响应。 | 原HTTP读取先全量再限量且DNS校验与连接分离。 | 已修复且验证 | aiohttp受控resolver绑定已验证IP；原主机TLS验证；手动重定向、总期限、解压流上限。 | 本地HTTP/HTTPS、错误TLS主机、gzip、非全局IPv4/IPv6、超时等34 passed。 | S1提交；测试只用本地服务；没有实测生产防火墙/出网代理。 |
| A05 | `C/config.py:202–204` 注释声称生产默认关闭 fault injection，实际默认 True；`A/routers/admin.py:571–604` 依赖管理员和该开关。尚未核验实际生产 env。 | prod默认故障注入True已核对，正式Secret与模型模式需fail-closed。 | 已修复且验证 | prod默认关；显式管理授权后才可启用；拒绝prod private-host导入和stub/replay/record。 | 34项Web/生产/安全测试；权限由当前PG角色决定。 | S1提交；服务器实际prod环境未读取；管理网络隔离仍须部署配置。 |
| A06 | `A/routers/account.py:88–215` 删除账号与清理 Outbox；`W/purge.py:44–104` 删除向量、对象、Redis 和 checkpoint；运行中的 Agent、导出、摄取、反思等是否在账号删除后继续发布未统一验证。 | 原延迟export可在删除后发布；旧checkpoint外键拒绝但错误不明确；注销可遗留无管理员机构。 | 已修复且验证 | 当前账号/Context guard、Checkpoint和认领检查；导出写前写后核验并清本操作目录；注销锁与last-admin政策。 | 真实SDK运行中注销/旧Checkpoint/延迟导出；23项认证/57项边界通过。 | S1提交；历史聊天、已下载导出、供应商记录、WAL/备份不会因此全平台立即擦除；导出资源预算继续在S6复核。 |
| D01 | `A/services.py:1409–1488` 在 `tenant_session()` 内认领 submission 后 `await grade_short()`；`A/routers/reviews.py:320–393` 持有 ErrorItem 行锁并等待 LLM。长事务占连接、锁和数据库资源；如果调用成功但业务提交失败可能重复花费。 | 真实PG复现Quiz/Review持锁等待模型；现已短事务认领→事务外评分/分类→持久评分→CAS证据提交 | 已修复且验证 | grading_work、record_attempts/_answer_review；pending原文/attempt保留、取消/过期认领/缓存恢复 | test_final_learning、test_assessment_submissions、0049迁移；84/25/13/11回归 | S4提交；PG评分缓存写失败仍可能重调供应商，未声称任意故障零重复费用 |
| D02 | `A/grading.py:12–56` JSON 分数范围验证已存在，但评分规则、题干、答案、学生回答拼成单个 user 消息。`services.py:1482–1488` LLM 分数用于正式证据。 | 评分/分类/申诉规则System与原文User分离；非法、未知分数不写错误证据 | 已修复且验证 | grade_short、classify_error_cause、appeal_score parse_grade和版本复核 | test_grading、feedback_appeal、assessment_submissions及Web pending | S4提交；控制模型只验证结构/边界；模型分数仍为0.5权重观察，不是教师权威 |
| D03 | `A/assessment_submissions.py:23–30` 无幂等键时生成随机 UUID；`services.py:1467–1471` 跳过未知/重复题 ID。已有按键锁和 fingerprint（45–81）。 | 重复与未知question_id原先静默忽略，已原子422；正式客户端保留稳定key，真实新轮允许新key | 已修复且验证 | INVALID_QUESTION_SET、明确部分提交/缺题字段；保留旧提交及客户端key语义 | test_final_learning、test_metacognition_flow、assessment_submissions | S4提交；无key无法识别网络重放，按新的作答处理 |
| D04 | `A/services.py:1097–1156` 已用 learner/KC advisory lock、证据去重和行锁维护 BKT；不是没有幂等。多证据事务跨多个 KC 的全局锁顺序、申诉后的证据重算、课程 KC 合并与历史作答归属需核查。 | 复现纠正丢后续证据；现以稳定event_order/结果/参数重放投影，整事务KC统一锁序 | 已修复且验证 | MasteryLog event_order/is_correct/params_json；correct_mastery_evidence、LearningEvent纠正；last_seen单调 | 真实PG后续/同一事务时间/迟到证据、反馈申诉及BKT/FSRS回归 | S4提交；历史未知顺序/判定需人工；确认Plan和已有FSRS历史不自动撤销 |
| D05 | `A/wallet.py:424–442,462–472` 钱包预检只查余额是否大于零，异常 fail-open；`A/usage.py:19–23` 明确允许负余额。`A/budget.py:73–103` Lua 比较当前消费与上限而非消费+预扣；定额预扣不是真实最大费用。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| D06 | `C/gateway/mixin_live_calls.py:308–318` 取消/异常会退预扣；`A/budget.py:143–158,342–374` 有 pending/usage_unknown 以及 Redis 用量回放。`mixin_live_calls.py:1087–1104` settle 失败日志后仍尝试 sink。网络超时/断流可能已被供应商计费，Redis 与 PG 双失败也可能留下不确定结算。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| D07 | `C/harness/collaboration.py:28–61` TeamBudgetGateway 只在调用前检查已消费 cost 并增加 calls，cost 在返回后累加；并行子 Agent 可同时通过金额检查，预算可能超出。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| E01 | `C/tools/web_search.py:33,50–77` 搜索 fallback cache 普通 dict，TTL 只用于读取时判断，没有容量/过期回收。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| E02 | `A/routers/chat_stream.py:151–157,574–595` 缓存入口已排除画像、已有启用 Memory、多轮、未成年人等；缓存写入使用入口 cacheable 和 `completion_tokens=len(answer)`。`C/cache/answer_cache.py:107–151` key 包含模型部分指纹、kb_version，填充锁仅进程内。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| E03 | `W/export.py:255–287` 原始文件 bytes 先累积到 source_files，再 BytesIO 构造整个 ZIP。`A/uploads.py:23–40` 有分块限量但最终仍全量 bytes；限量可控不等于峰值内存可忽略。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| E04 | `A/routers/auth.py:363–378,566–577` bcrypt 同步运算在 async 请求和数据库会话内；高并发下可能阻塞 event loop。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| E05 | `A/routers/tutor.py:141–182` 使用 ARQ job_id 与 Redis result 状态；`W/tutor_turns.py:39–68` 执行前复核账号与成员，部分权限来自入队身份。 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| B01 | `C/education/memory.py:36–85` + `A/routers/profile.py:389–404`：物理删最新记忆后旧观察可能复活（原审查最小复现实验：before=[new,understood]，after=[old,confused]）。 | MemoryHead明确当前观察与删除失效边界；删除/过期/抑制不复活历史 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_lifecycle、test_task_memory | 4220450；删除长期记忆不等于删除原始聊天/供应商记录 |
| B02 | `A/services.py:340–441`：按 kind/kc/text 内容去重，误丢不同时间的同文新观察；按写入时间保留100条可能淘汰用户纠正。 | source event幂等、同文新观察可更新、纠正优先裁剪已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_lifecycle、test_memory_async | 4220450；真实新事件允许同文本，不永久哈希禁记 |
| B03 | `A/learner_memory.py:63–82`：用户级 extraction_after + 全局 fingerprint，单条删除误伤无关来源、拦截合法新消息。 | 范围删除水位与无原文来源receipt已存在；全局revision仅拒绝旧worker | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_lifecycle、test_memory_async | 4220450；course/user删除语义区分；tombstone不是永久文本封禁 |
| B04 | `A/learner_memory.py:80–82`、`A/harness_runtime.py:94–129`、`C/harness/task.py:42–54`：全用户 archive 清空；revision 拦截旧归档回写，但不能停止在途 SDK；旧业务聊天/摘要可能重新注入。 | Memory/version依赖与context_generation已解耦；模型/工具/Checkpoint/正式提交拦截 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_context及S1/S2发布并发 | 4220450；已输出内容/原始聊天不承诺抹除；未知历史归档保守重建 |
| B05 | `A/learner_memory.py:116–223`：语义分支有最终 revision 复核，词法分支没有；懒生成 embedding，冷路径多批串行，4s 超时。 | 异步ARQ embedding、revision/key CAS、词法与有界补算版本复核已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_async及100记忆真实PG性能 | 4220450；固定零延迟向量不代表语义模型质量；PG REAL[]规模扩展延期 |
| B06 | `W/reflection.py:133–247`、`A/routers/chat_support.py:275+`：每五轮投递，执行时读最近10条消息，可能漏掉排队期间旧消息。提取 prompt 混合规则与数据。 | 持久提取范围/偏移/游标与失败有限重试已存在；System规则/User数据分离 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_memory_async、test_reflection | 4220450；部分无来源输出不推进；不使用真实付费模型 |
| B07 | `C/education/guided_plan.py:212+`、`toolkit.py:210–251`：长期 Memory 有工具但不保证预取。 | Guided prepare_context相关Memory预取、独立字段、权限/数量/字符预算已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_plan_memory_prefetch、test_plan_memory_scope | 4220450；本次目标/预算及正式证据优先，Memory不改BKT |
| B08 | `C/harness/bridge.mjs`、`C/harness/gateway.py:327–334,405–427`：SDK options.tools 已传回，Python 重构全部宿主工具；返回调用仅按全局表检查。 | SDK当前工具与宿主授权交集已存在；compaction无工具权限 | 已完成无需改 | 保留既有实现，只有测试/记录 | S1 harness_boundaries、S3 test_dsh_runtime | 4220450；工具schema是执行边界的一部分，不声称prompt能保证安全 |
| B09 | `C/harness/gateway.py:315–324` chat overlay 按最后 user 定位，宿主额外消息影响上下文长度；context_window 固定配置与实际模型能力可能不一致。 | 明确当前消息锚点、路由capacity/工具/视觉能力复核、图片不写归档已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | S2 native_agent_tasks及S3 dsh_runtime | 4220450；默认1,000,000 tokens窗口与100MiB归档是不同单位；模拟小窗口仅用于测试 |
| B10 | `C/harness/gateway.py:126–146,154–275` 同步全量文件快照 Base64、独立 runtime 启停；`to_thread(start)` 取消可能与真实同步启动交错。 | 启动/恢复/关闭/Checkpoint/超限故障回归通过，原生SDK公开接口保留 | 已完成无需改 | 保留既有实现，只有测试/记录 | S1 harness_boundaries、S3 dsh_runtime及5样本实测 | 4220450；全量归档保持；增量存储/DB WAL规模测量延期，无实测必要不重构 |
| C01 | `C/embedding/sparse.py:23–70` 固定 avgdl、TF 饱和，无语料 IDF；`C/vectorstore/milvus_store.py` sparse IP + RRF 不会自动补齐 IDF。 | 真实Milvus3.0.7/pymilvus3.0.4原生BM25、IDF/长度/中文/过滤/迁移/回滚通过；完整15题同口径评测缺冻结语料/receipt | 阻塞（完整教材评测输入缺失） | 保留已有原生BM25；不连接历史用户数据 | S2新环境11项Milvus、S3真实完整qrels三文档 | 代码无已复现P0；全量质量/顺序并行BGE-M3延迟未重新测 |
| C02 | `C/retrieval/service.py:47–148` dense/sparse 顺序 await，融合后截断；`C/education/toolkit.py:310–359,411–416` 多轮 evidence 容量截断可能丢新证据、confident 最后查询覆盖。 | Dense embedding与raw-query BM25有界并行，显式降级/异常；registry与active证据分离 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_retrieval_service、test_evidence_management、test_evidence_registry | 4220450；跨查询排名融合，不混原始分；三文档qrels仅验证正确性 |
| C03 | `A/routers/kb.py` 删除/Outbox；`C/retrieval/service.py:52–62`、`toolkit.py:319–345`：物理清理未完成前旧向量可能仍可检索，现有路径未看到逐候选 PG 权威版本验证。 | PG权威文档/子块/发布代际与当前ACL批量复核已存在；清理前不可见 | 已完成无需改 | 保留既有实现，只有测试/记录 | S1/S3 test_document_consistency、S1 org_kb | 4220450；向量清理最终一致，不能误称跨库原子事务 |
| C04 | `W/ingestion.py:645–708` 先删除旧向量再 upsert；失败存在检索空窗；文档锁失效与旧写入交错需验证。 | 独立build/published generation、部分upsert保留旧发布、按代际清理已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_document_consistency及迁移test_migration_document_publication | 4220450；生产旧索引未操作；不中断依赖已有有效发布代际 |
| C05 | `A/routers/kb.py:315–390` 业务记录、原文件、Redis 入队分步；`W/ingestion.py:818–971` watchdog 依赖启动后登记，未入队/登记前退出可能漏恢复。 | PG投递意图/source-ready/claim与补偿扫描已存在，登记前退出可恢复 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_document_consistency、test_pdf_recognition_ingestion | 4220450；跨对象存储/PG/Redis非原子；补偿必须持续运行 |
| C06 | `C/chunking/structural.py` 表格原子、公式与长文本分块；`W/ingestion.py` PDF 混合识别和 Chunk 持久化。 | 父子/页码/超表格公式/中文字节上限与无文本/OCR失败回归通过 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_chunking、test_document_recognition、test_pdf_recognition_ingestion、S2 Milvus | 4220450；保留分块质量，token估计不称精确；无教材质量提升结论 |
| C07 | `C/education/qa.py:411–536` 引用、支持性核验已有；局部严格规则不等于真实性/完整性保证。 | 来源授权和支持核验/拒答代理与实际QA指标区分，独立qrels已存在 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_qrels_eval及run_evidence_regression真实Milvus | 4220450；教材qrels不完整，不能称完整Chunk Recall；真实模型端到端质量未测 |
| D08 | `A/services.py:795+` 稳定 Plan ID、用户级锁、active 部分唯一索引已有；A 确认保存失败、B 后续成功、A 重试可能覆盖 B。 | 确认发布代际与稳定Plan ID，旧重放不激活已归档计划 | 已完成无需改 | 保留既有实现，只有测试/记录 | S2 test_plan_publication | 4220450；保留最新确认意图优先；旧确认失败不覆盖新计划 |
| D09 | `A/routers/threads.py:101–340` Agent completed 与 plan_delivery 独立；待保存主要靠客户端恢复。 | PG发布意图/有限补偿与程序重试已存在，确认保存失败恢复零模型调用 | 已完成无需改 | 保留既有实现，只有测试/记录 | S2 test_plan_publication、S3 test_harness_recovery | 4220450；未用另一套Agent loop代替业务恢复 |
| E06 | `A/routers/chat.py` 进程内 Producer/SSE queue 无界；`A/harness_runtime.py` 本地 semaphore 与会话锁连接占用。 | 活动/等待准入与有界事件buffer已存在，慢消费者/断开不阻塞落库 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_task_stream_buffer、test_runtime_resources、S2 stream_auth_fix | 4220450；不能跨机器恢复原协程；最终业务记录可恢复 |
| E07 | `A/ratelimit.py` 用户 token bucket；每实例并发不等于全局模型配额。 | 进程/等待/供应商门控已存在，拒绝超限与取消回收验证通过 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_runtime_resources及S1边界、S3 dsh_runtime | 4220450；分布式公平/全局硬配额/5000并发无规模证据，延期；不宣称生产吞吐 |
| E08 | `W/cleanup_outbox.py:208–584` 已有 SKIP LOCKED、租约、心跳、claim token、退避与进度。 | SKIP LOCKED/租约/心跳/claim token/退避/进度已存在，旧claim不能最终标记 | 已完成无需改 | 保留既有实现，只有测试/记录 | test_cleanup_outbox与test_cleanup_progress单元/真实PG | 4220450；claim UUID不构成外部系统单调fencing；幂等删除最终一致 |
| F01 | `A/registration_invites.py`, `email_verification.py`, `captcha.py`, `emailer.py`, `routers/auth.py` 注册/邮件/邀请码/找回密码 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F02 | `A/model_credentials.py`, `routers/settings.py`, `C/gateway/openai_gateway.py:_resolve_credential` | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F03 | `A/routers/kb.py`, `A/kb_kc_graph.py`, `A/kc_hierarchy.py`, `W/kc_bootstrap.py`, `C/kc/*` | 稳定KC ID/课程隔离/DAG/重建已存在；评分发布重新校验当前课程KC | 已完成无需改 | 保留KC架构，复用规范化与当前授权验证 | unit KC/bootstrap/kb_kc_graph/quiz_kc_scope；integration quiz_kc_loop/kb_kc_graph_endpoint | S4提交；没有增加KC合并新功能，未知历史节点保留引用边界 |
| F04 | `A/plan_concepts.py`, `plan_adjust.py`, `routers/plans.py` | goal_only/course_bound、稳定任务ID/先修锁/版本调整/完成任务约束已有 | 已完成无需改 | 保留plan_concepts/plan_adjust，评分pending不完成任务 | plan_concepts_endpoint、plan_reinforcement_evidence、S2 publication | S4提交；纠正后的未来推荐使用新证据，不自动重排确认Plan |
| F05 | `A/routers/resources.py`, `W/resources.py`, `A/routers/assessments.py`, `ocr_confidence.py` | OCR/资料核验、题目编辑与历史作答限制、跨资源隔离已有 | 已完成无需改 | 保留ResourceQuestion/Assessment业务核验契约，不新增识题或评分框架 | learning_resources、error_imports、resource相关既有集成 | S4提交；真实OCR/模型质量未重测；未核验数据不作正式证据 |
| F06 | `A/routers/error_imports.py`, `error_analysis.py`, `W/error_import_cleanup.py`, `A/routers/reviews.py` | 错题导入草案/核验、共享题清理/变式来源保留；申诉CAS与投影纠正已补修 | 已修复且验证 | appeal_score源快照/当前权限/严格分数解析；旧未复习错题归档；不重写FSRS历史 | error_imports、reviews_flow、feedback_appeal、final_learning | S4提交；进一步相反纠正需人工；不存在自动销毁历史作答承诺 |
| F07 | `C/mastery/bkt.py`, `scheduler.py`, `fsrs_fit.py`, `A/fsrs_params.py`, `metacognition.py`, `preference_signals.py` | BKT固定参数/权重和FSRS真实库保持；修正后续证据丢失、迟到last_seen与复习时间边界 | 已修复且验证 | 稳定观察顺序/参数快照、统一锁序；FSRS旧时间拒绝；Memory不改学情 | 141单元含BKT/FSRS拟合/参数；真实PG纠正/时间/幂等 | S4提交；FSRS参数拟合仍有样本门槛；不将shadow结果声称生产提升 |
| F08 | `A/profile_summary.py`, `routers/preferences.py`, `reports.py`, `W/reports.py`, `routers/next_actions.py`, `practice_recommendation.py` | 画像按user/role/KB分桶，报告用正式事实，Memory独立；纠正同步LearningEvent投影 | 已修复且验证 | 保留profile/report推荐；D04补修正式统计来源 | profile_reports、metacognition_flow、tutor_profile及计划闭环 | S4提交；画像TTL60秒保留；模型叙事不是统计或学习收益证据 |
| F09 | `A/routers/chat_attachments.py`, `tutor_attachments.py`, `W/tutor_recognition.py`, `C/parsing/*`, `storage.py`, `storage_minio.py` | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F10 | `A/routers/teacher.py`, `admin.py`, `ops.py`, `feedback.py`, `answer_ratings.py`, `evals.py` | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F11 | `C/observability.py`, `gateway/recorder.py`, `mixin_replay.py`, `A/usage.py`, `W/retention.py` | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F12 | `F/lib/api.ts`, `auth-context.tsx`, `sse.ts`, `polling.ts`, `request-epoch.ts`, `F/app/chat/*`, plans/quiz/tutor 页面 | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
| F13 | `A/main.py`, `db.py`, `middleware.py`, `C/config.py`, `compose*.yml`, `deploy/*`, `alembic/versions/*`, `.github/workflows/ci.yml` | S0已列入范围；待按阶段核查最新版 | 未验证 | — | — | — |
