# 最终整改状态

当前公网入口 **https://suwen.adfgt.xyz**，唯一学生账号保留，API/Worker 使用
`e338eb9d6e2b`，Web 的课程文件夹布局使用 `ed0f34595c1a`。
会话按“置顶 → 课程文件夹 → 最近”组织，课程内展开真实关联的会话，辅导讲解有独立入口；
回到会话恢复最近使用的资料范围。推荐问题已使用共享公式渲染，重命名的异步时间字段错误已修复。
最新前端 **232 passed**，真实隔离 PostgreSQL 的课程隔离、重命名与 Memory 回归 **9 passed**。
30 条确认测试会话、3 条测试记忆和 1 份关联测试辅导草案已清理；正式课程、教材及 Plan 保留。
本次完整多轮 Memory 体验、失败样本、上线与清理边界见
[native-live-deployment.md](native-live-deployment.md) 的“会话分类、公式入口与测试数据收尾”。
公式识别、长公式纠错、无效 TeX 边界、引用卡片/抽屉和 PDF 字体标题判断已完成通用整改；
此前公式专项为 68 项前端、37 项 PDF/分块通过，1 项本机集成测试跳过；最新前端全量见上文。
两份真实 PDF 均发布 v2，中文 11 页全部 Basic，论文 9 页 Basic/6 页原生文本；
真实在线问答得到 4 条可打开引用。详细源码、实际命令、单请求时延、运维失败、
增强门槛及 OCR 边界见 [native-live-deployment.md](native-live-deployment.md) 的“公网与教材公式验证”。

最新在线实测与服务器状态见 [native-live-deployment.md](native-live-deployment.md)；
以下各阶段保留当时的执行记录，付费授权、部署及数据状态以对应阶段说明为准。

执行日期：2026-12-14（Asia/Shanghai）。基线分支 course-learning，HEAD 1ad72c60b56990866fe2bad551cf82c249ff9e80，开始时工作区干净。严格按 S0→S7 执行，不使用子智能体，不执行真实付费调用、生产迁移或历史数据删除。

审查输入完整读取：/home/shunw/最终修改/suwen_final_audit.md 与 suwen_final_codex_prompt.md。审查行号仅作线索。S0 不修改业务代码。已有整改记录见 eval/results/suwen-batch-reliability-20261214.json；其中的历史通过结果与本次新运行分开记录。

仅复用此前已存在的只读audit-staging稿件，不启动或委派任何子智能体。L01–L34已经按最终业务源码 `175b20629ef91b75d8a96cd57ce4287474bae396` 用AST逐定义校准，完整源码ZIP的交付Commit另见ZIP旁清单。

本次可验证源码和工程回归完成；完整教材质量评测、真实付费模型评测及生产部署/存量/备份恢复仍阻塞或未执行，不能宣称生产就绪。没有已复现但未修的P0代码缺陷；未知环境风险不冒称已验证。

## 阶段

| 阶段 | 状态 | 证据 / Commit |
|---|---|---|
| S0 | 已完成 | 静态检查退出0；1116 passed、12 skipped；文档检查器5测试通过；基线无失败；1846d6af5a20d9b66f4a5cc70787ef395c9330e9 |
| S1 | 已完成 | 23项认证/生命周期、57项边界、34项出网/生产、38项外围、1项迁移、4项Web通过；详见test-report；e141838038c1059d428972997ba75b21e87d19a0 |
| S2 | 已完成 | 正式新环境49项SDK/Milvus、17项PG回归；24项阶段回归；18项诊断；7项离线兼容；静态检查通过；ffc13cb7823d92975396eb5593a2cd738f293479 |
| S3 | 已完成 | 155单元、76集成、4迁移、22合成Memory及真实Milvus完整qrels通过；教材全量同口径评测阻塞；4220450f9b4fe22bd28095fbc9525dbf46b617ed |
| S4 | 已完成 | 84项学习回归、141项单元、13项迁移/竞态、25项缓存恢复、11项ID回归、3项Web通过；0049仅隔离PG验证；780e4e3e7636853d0c0832a621d6f3225a9503d9 |
| S5 | 已完成 | 120项回归、32项集成、10项真实本地Provider/PG/Redis；补查47项回归与静态通过；50aac622024493c1e12525c817448262c9a8c174 |
| S6 | 已完成 | 34单元、26集成、48外围通过（旧夹具1失败已修正并22项重跑）；65缓存/保留回归、0051迁移1项、静态通过；ff061ca97cfb50dfe594a093d5d2e83e1c28ef53 |
| S7 | 已完成（可验证交付） | 全量1165单元、381集成、28独立迁移、196Web通过；后续补修31/14、7、62/42定向通过；34链路/58编号/源码ZIP；业务源码175b206 |

## 编号矩阵

未验证不等于缺陷；既有修改只在测试证据确认后更改状态。每阶段更新证据、修改、测试和提交。

| ID | 原问题 / 检查范围 | 最新证据与状态说明 | 状态 | 实际修改 | 测试 | Commit / 剩余边界 |
|---|---|---|---|---|---|---|
| H01 | `packages/core/pyproject.toml:33` legacy-migration 包含 LangGraph；`.github/workflows/ci.yml:58` 安装该 extra；`scripts/migrate_legacy_harness.py:54` 导入 AsyncPostgresSaver；`A/routers/chat_sessions.py:125+`、`W/purge.py`、`W/retention.py`、`scripts/purge_runtime_data.py` 存在旧检查点清理；`tests/integration/test_migration_0039.py` 使用旧框架；`docs/development.md` 有迁移说明。 | 正式API/Worker/主CI不安装或导入LangGraph；旧迁移与测试隔离，静态SQL支持缺表/部分旧表 | 已修复且验证 | 历史extras/scripts/tests隔离；定向清理helper/Retention | 真实PG清理、旧归档/RLS迁移6项、新环境17项 | ffc13cb；旧库真实存量未读取，不删旧表；离线迁移需冻结并获授权 |
| H02 | `C/harness/task.py:121–131` 在缺少 _architecture 时依据旧 archive/pending 选择 single；`C/config.py:170` 正式默认 guided；`tests/unit/test_guided_plan.py:266` 有 legacy checkpoint 兼容测试；旧 `submit_plan_draft` / `publish_plan` 与 Guided `submit_learning_activities` 并存。 | 默认Guided；旧合法pending由程序确认发布，Prompt Bundle保留，无隐式Single猜测 | 已修复且验证 | AgentTask.run历史草案分支；未知旧archive新Session | 37项计划/SDK与24项PG回归；旧确认零模型调用 | ffc13cb；Single仍为显式原生SDK实验；Team显式启用且保留审查 |
| H03 | `C/config.py:445` 默认 Qdrant；`C/vectorstore/qdrant_store.py`、`vectorstore/__init__.py`、依赖及 `scripts/reembed_ollama.py`、`repair_missing_vectors.py`、`diagnose_pending_cleanup.py`、`purge_runtime_data.py`、`migrate_qdrant_to_milvus.py` 保留旧后端。 | 正式factory/cache/readiness/运维均使用Milvus；没有Qdrant fallback | 已修复且验证 | qdrant-client移至legacy-vector；正式repair/drift/diagnostic；cache移除旧分支 | 14项真实cache、49项新环境含11项原生BM25、1项离线Qdrant→Milvus | ffc13cb；生产数据未迁移/删除；旧索引保留，完整语料评测见S3/S7 |
| H04 | 原生接入存在宿主业务层与 SDK 两层，不能仅通过文件名识别重复执行器。 | Python→Bridge→固定SDK为唯一正式模型工具循环；业务HITL/校验/状态保留 | 已修复且验证 | 验证已有原生架构；仅删除隐式旧计划执行入口 | 新环境49项包含chat/qa/plan/quiz/tutor/恢复；协作真实SDK回归 | ffc13cb；控制模型证明运行机制，不能证明真实模型质量 |
| H05 | 全仓仍可能有过期注释、配置别名、脚本、历史文档、测试与依赖；本项为审查任务，不是全部已确认死代码。 | CI/Compose/config模板/运维/README及维护文档与正式Harness+Milvus对应 | 已修复且验证 | 清理失效后端注释；旧命令只提供离线兼容，bulk操作正式入口拒绝 | 新环境静态/Ruff/compile/docs/pip check、依赖拦截及定向回归 | ffc13cb；API qdrant_points与旧分页参数保留别名；每个兼容点见architecture；旧Qdrant Outbox留失败记录，需离线处理存量 |
| A01 | `A/routers/auth.py:405–437`：refresh 查询旧令牌未加行锁，撤销旧令牌和 `_issue_refresh()`（130–142）的新令牌插入分属两事务。并发刷新可能各自看到未撤销状态；中途失败可能没有新令牌；重放全家撤销与新令牌发放存在交错。 | 认证轮换已复现双后继；同用户Auth锁+旧token行锁，同事务消费/签发；五秒竞争409，窗口外重放持久撤销。 | 已修复且验证 | auth_lifecycle.py；routers/auth.py；Web同源锁与auth epoch。 | test_final_security.py与auth/password回归23 passed；Web4 passed。 | e141838038c1059d428972997ba75b21e87d19a0；响应丢失不能凭旧明文取回后继；无新cookie时需重新登录。 |
| A02 | `A/routers/auth.py:566–583`：reset token 查询未锁定，检查未使用后更新密码/used_at；一次性令牌可能在并发中被两次接受。`A/deps.py:121–140` 仅检查 jti 黑名单、账号状态和成员关系，旧 access token 不因单纯吊销 refresh token 自动失效。 | reset并发重复消费及旧access仍有效已复现；当前User状态/角色/auth_revision是权威。 | 已修复且验证 | 新0048；reset同用户锁原子消费；封禁递增代际，解封需重新登录。 | 23项认证/生命周期及57项边界通过；0048迁移1 passed。 | e141838038c1059d428972997ba75b21e87d19a0；合法已接受业务状态保留；已发出的输出不可撤回；不声称删除全部会话历史。 |
| A03 | `A/routers/orgs.py:197–203,219–235`：删除/退出先统计 admin 数量，再删除成员，未见 org 级互斥。同一机构两名管理员同时退出/被删除可能失去最后管理员。`A/deps.py:58–91` 成员缓存先读 PG 后写 Redis，撤销与旧读回填可能交错。 | 真实PG证明原成员变更忽略Org行锁；旧Redis成员快照可重新授权。 | 已修复且验证 | Org行锁内重核成员/admin数；组织创建/加入/退出/删除与账号注销同锁顺序；授权读PG。 | test_final_security两管理员/Redis缓存；57项边界通过。 | e141838038c1059d428972997ba75b21e87d19a0；允许最后一名成员退出留空机构；有其他成员时最后admin不可退出/注销。 |
| A04 | `C/parsing/web.py:16–18,92–132,186–211` 已注释 DNS rebinding 残余风险；`client.get()` 完整读取响应后才检查 5MB，大小限制不能防止读入巨量响应。 | 原HTTP读取先全量再限量且DNS校验与连接分离。 | 已修复且验证 | aiohttp受控resolver绑定已验证IP；原主机TLS验证；手动重定向、总期限、解压流上限。 | 本地HTTP/HTTPS、错误TLS主机、gzip、非全局IPv4/IPv6、超时等34 passed。 | e141838038c1059d428972997ba75b21e87d19a0；测试只用本地服务；没有实测生产防火墙/出网代理。 |
| A05 | `C/config.py:202–204` 注释声称生产默认关闭 fault injection，实际默认 True；`A/routers/admin.py:571–604` 依赖管理员和该开关。尚未核验实际生产 env。 | prod默认故障注入True已核对，正式Secret与模型模式需fail-closed。 | 已修复且验证 | prod默认关；显式管理授权后才可启用；拒绝prod private-host导入和stub/replay/record。 | 34项Web/生产/安全测试；权限由当前PG角色决定。 | e141838038c1059d428972997ba75b21e87d19a0；服务器实际prod环境未读取；管理网络隔离仍须部署配置。 |
| A06 | `A/routers/account.py:88–215` 删除账号与清理 Outbox；`W/purge.py:44–104` 删除向量、对象、Redis 和 checkpoint；运行中的 Agent、导出、摄取、反思等是否在账号删除后继续发布未统一验证。 | 原延迟export可在删除后发布；旧checkpoint外键拒绝但错误不明确；注销可遗留无管理员机构。 | 已修复且验证 | 当前账号/Context guard、Checkpoint和认领检查；导出写前写后核验并清本操作目录；注销锁与last-admin政策。 | 真实SDK运行中注销/旧Checkpoint/延迟导出；23项认证/57项边界通过。 | e141838038c1059d428972997ba75b21e87d19a0；历史聊天、已下载导出、供应商记录、WAL/备份不会因此全平台立即擦除；导出资源预算继续在S6复核。 |
| D01 | `A/services.py:1409–1488` 在 `tenant_session()` 内认领 submission 后 `await grade_short()`；`A/routers/reviews.py:320–393` 持有 ErrorItem 行锁并等待 LLM。长事务占连接、锁和数据库资源；如果调用成功但业务提交失败可能重复花费。 | 真实PG复现Quiz/Review持锁等待模型；现已短事务认领→事务外评分/分类→持久评分→CAS证据提交 | 已修复且验证 | grading_work、record_attempts/_answer_review；pending原文/attempt保留、取消/过期认领/缓存恢复 | test_final_learning、test_assessment_submissions、0049迁移；84/25/13/11回归 | 780e4e3e7636853d0c0832a621d6f3225a9503d9；PG评分缓存写失败仍可能重调供应商，未声称任意故障零重复费用 |
| D02 | `A/grading.py:12–56` JSON 分数范围验证已存在，但评分规则、题干、答案、学生回答拼成单个 user 消息。`services.py:1482–1488` LLM 分数用于正式证据。 | 评分/分类/申诉规则System与原文User分离；非法、未知分数不写错误证据 | 已修复且验证 | grade_short、classify_error_cause、appeal_score parse_grade和版本复核 | test_grading、feedback_appeal、assessment_submissions及Web pending | 780e4e3e7636853d0c0832a621d6f3225a9503d9；控制模型只验证结构/边界；模型分数仍为0.5权重观察，不是教师权威 |
| D03 | `A/assessment_submissions.py:23–30` 无幂等键时生成随机 UUID；`services.py:1467–1471` 跳过未知/重复题 ID。已有按键锁和 fingerprint（45–81）。 | 重复与未知question_id原先静默忽略，已原子422；正式客户端保留稳定key，真实新轮允许新key | 已修复且验证 | INVALID_QUESTION_SET、明确部分提交/缺题字段；保留旧提交及客户端key语义 | test_final_learning、test_metacognition_flow、assessment_submissions | 780e4e3e7636853d0c0832a621d6f3225a9503d9；无key无法识别网络重放，按新的作答处理 |
| D04 | `A/services.py:1097–1156` 已用 learner/KC advisory lock、证据去重和行锁维护 BKT；不是没有幂等。多证据事务跨多个 KC 的全局锁顺序、申诉后的证据重算、课程 KC 合并与历史作答归属需核查。 | 复现纠正丢后续证据；现以稳定event_order/结果/参数重放投影，整事务KC统一锁序 | 已修复且验证 | MasteryLog event_order/is_correct/params_json；correct_mastery_evidence、LearningEvent纠正；last_seen单调 | 真实PG后续/同一事务时间/迟到证据、反馈申诉及BKT/FSRS回归 | 780e4e3e7636853d0c0832a621d6f3225a9503d9；历史未知顺序/判定需人工；确认Plan和已有FSRS历史不自动撤销 |
| D05 | `A/wallet.py:424–442,462–472` 钱包预检只查余额是否大于零，异常 fail-open；`A/usage.py:19–23` 明确允许负余额。`A/budget.py:73–103` Lua 比较当前消费与上限而非消费+预扣；定额预扣不是真实最大费用。 | 保留软额度：在途可透支，后续请求停止；故障时需至少一个可靠费用记录通道 | 已修复且验证 | 当前角色实时授权；重试不绕过预算拒绝 | test_final_billing并发余额/Redis与PG故障、wallet/budget回归 | 50aac622024493c1e12525c817448262c9a8c174；不声称硬金额上界 |
| D06 | `C/gateway/mixin_live_calls.py:308–318` 取消/异常会退预扣；`A/budget.py:143–158,342–374` 有 pending/usage_unknown 以及 Redis 用量回放。`mixin_live_calls.py:1087–1104` settle 失败日志后仍尝试 sink。网络超时/断流可能已被供应商计费，Redis 与 PG 双失败也可能留下不确定结算。 | 本地Provider复现取消全额退款；每个真实attempt独立ID，pending/actual/unknown/not_sent/known_zero | 已修复且验证 | ProviderAttempt、Redis/PG双通道及回放；未知费用保留预扣，已知费用幂等扣账 | 真实本地Provider+PG/Redis10项，重复回放/成功响应丢失/注销 | 50aac622024493c1e12525c817448262c9a8c174；双通道同时丢失完成结果时需人工对账，不保证供应商exactly-once |
| D07 | `C/harness/collaboration.py:28–61` TeamBudgetGateway 只在调用前检查已消费 cost 并增加 calls，cost 在返回后累加；并行子 Agent 可同时通过金额检查，预算可能超出。 | calls为原子硬计数，金额为原软额度；在途可超出、恢复保留计数，重试token/cost分项 | 已修复且验证 | TeamBudgetGateway记录attempt/unknown/inflight并处理取消；配置calls从1起 | agent_collaboration、final_billing与预算回归 | 50aac622024493c1e12525c817448262c9a8c174；可选Team，金额不冒称硬约束 |
| E01 | `C/tools/web_search.py:33,50–77` 搜索 fallback cache 普通 dict，TTL 只用于读取时判断，没有容量/过期回收。 | 确认无界dict与异常原文日志；改为容量可配的LRU/TTL，服务上限内规范query/results | 已修复且验证 | TavilySearch容量256、过期回收、结果字段限制、脱敏异常 | final_resources/search、web_search34项回归 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；没有真实Tavily费用/供应商质量测试 |
| E02 | `A/routers/chat_stream.py:151–157,574–595` 缓存入口已排除画像、已有启用 Memory、多轮、未成年人等；缓存写入使用入口 cacheable 和 `completion_tokens=len(answer)`。`C/cache/answer_cache.py:107–151` key 包含模型部分指纹、kb_version，填充锁仅进程内。 | 字符数冒充token与写入状态漂移已确认；共享缓存保留原准入与PG引用校验 | 已修复且验证 | 写前重查Memory/依赖/profile/grants/KB版本；v4缓存空间含Prompt内容指纹，实验override不共享；无answer-only usage记0 unknown，旧缓存不当真实token | final_resources状态漂移；65项真实Milvus缓存与回归 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；跨实例单飞/语义完整qrels质量评测延期，单飞仍为进程内 |
| E03 | `W/export.py:255–287` 原始文件 bytes 先累积到 source_files，再 BytesIO 构造整个 ZIP。`A/uploads.py:23–40` 有分块限量但最终仍全量 bytes；限量可控不等于峰值内存可忽略。 | 导出全部bytes+BytesIO峰值叠加；目前逐1MiB流到临时文件并save_file发布 | 已修复且验证 | 有界metadata128MiB、单次1GiB、Worker startup共享并发2；ASGI解码/spool前限量；失败清本操作目录 | final_peripheral真实PG/Redis3MiB导出/超限；注销导出22回归 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；未量化生产峰值RAM/磁盘；metadata仍受上限的列表；MinIO仅接口测试 |
| E04 | `A/routers/auth.py:363–378,566–577` bcrypt 同步运算在 async 请求和数据库会话内；高并发下可能阻塞 event loop。 | bcrypt同步阻塞与事务内hash仍存在；改为4worker/16outstanding有界线程池 | 已修复且验证 | register/reset锁外计算、login/account锁外verify；取消直到真实结束才归还slot | 34项单元、26/22项PG认证生命周期；5+5样本bcrypt12实测 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；小样本tick P50 183.57→5.185ms，不声称总体登录QPS |
| E05 | `A/routers/tutor.py:141–182` 使用 ARQ job_id 与 Redis result 状态；`W/tutor_turns.py:39–68` 执行前复核账号与成员，部分权限来自入队身份。 | Redis TTL丢失后轮次可重调模型，role来自旧快照；改为PG receipt | 已修复且验证 | 0051 fingerprint/claim/result，重复/并发重放；当前PG角色；Redis仅投递；startup共享runtime_state供关停 | 真实PG/Redis asyncio.Event重复/丢result/越权，26集成；0051升级/回退 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；receipt30天保留；中途崩溃不盲重调，15min后显式interrupted需新turn；提交结果丢失不保证供应商零重复 |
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
| F01 | `A/registration_invites.py`, `email_verification.py`, `captcha.py`, `emailer.py`, `routers/auth.py` 注册/邮件/邀请码/找回密码 | Redis验证码原子消费、Invite行锁/使用计数与User同事务、邮箱/密码边界已存在；S1认证整改和S6锁外bcrypt通过 | 已完成无需改 | 保留邮件/邀请码产品语义，不使用真实SMTP；生产无邮件配置拒绝启动 | S1外围38项与认证23项、S6认证/生命周期26项、S7全量及62/42补修 | e141838、175b206；错误邀请码后邮箱码可能需重发，体验优化延后；真实发信/送达未测试 |
| F02 | `A/model_credentials.py`, `routers/settings.py`, `C/gateway/openai_gateway.py:_resolve_credential` | 当前BYOK AAD/用户隔离、固定地址、显式平台fallback与attempt标记 | 已完成无需改 | 保留授权契约，S5按真实attempt结算 | model_credentials/byok/provider与integration回归 | 密钥轮换仍需离线重加密，无自动key ring |
| F03 | `A/routers/kb.py`, `A/kb_kc_graph.py`, `A/kc_hierarchy.py`, `W/kc_bootstrap.py`, `C/kc/*` | 稳定KC ID/课程隔离/DAG/重建已存在；评分发布重新校验当前课程KC | 已完成无需改 | 保留KC架构，复用规范化与当前授权验证 | unit KC/bootstrap/kb_kc_graph/quiz_kc_scope；integration quiz_kc_loop/kb_kc_graph_endpoint | 780e4e3e7636853d0c0832a621d6f3225a9503d9；没有增加KC合并新功能，未知历史节点保留引用边界 |
| F04 | `A/plan_concepts.py`, `plan_adjust.py`, `routers/plans.py` | goal_only/course_bound、稳定任务ID/先修锁/版本调整/完成任务约束已有 | 已完成无需改 | 保留plan_concepts/plan_adjust，评分pending不完成任务 | plan_concepts_endpoint、plan_reinforcement_evidence、S2 publication | 780e4e3e7636853d0c0832a621d6f3225a9503d9；纠正后的未来推荐使用新证据，不自动重排确认Plan |
| F05 | `A/routers/resources.py`, `W/resources.py`, `A/routers/assessments.py`, `ocr_confidence.py` | OCR/资料核验、题目编辑与历史作答限制、跨资源隔离已有 | 已完成无需改 | 保留ResourceQuestion/Assessment业务核验契约，不新增识题或评分框架 | learning_resources、error_imports、resource相关既有集成 | 780e4e3e7636853d0c0832a621d6f3225a9503d9；真实OCR/模型质量未重测；未核验数据不作正式证据 |
| F06 | `A/routers/error_imports.py`, `error_analysis.py`, `W/error_import_cleanup.py`, `A/routers/reviews.py` | 错题导入草案/核验、共享题清理/变式来源保留；申诉CAS与投影纠正已补修 | 已修复且验证 | appeal_score源快照/当前权限/严格分数解析；旧未复习错题归档；不重写FSRS历史 | error_imports、reviews_flow、feedback_appeal、final_learning | 780e4e3e7636853d0c0832a621d6f3225a9503d9；进一步相反纠正需人工；不存在自动销毁历史作答承诺 |
| F07 | `C/mastery/bkt.py`, `scheduler.py`, `fsrs_fit.py`, `A/fsrs_params.py`, `metacognition.py`, `preference_signals.py` | BKT固定参数/权重和FSRS真实库保持；修正后续证据丢失、迟到last_seen与复习时间边界 | 已修复且验证 | 稳定观察顺序/参数快照、统一锁序；FSRS旧时间拒绝；Memory不改学情 | 141单元含BKT/FSRS拟合/参数；真实PG纠正/时间/幂等 | 780e4e3e7636853d0c0832a621d6f3225a9503d9；FSRS参数拟合仍有样本门槛；不将shadow结果声称生产提升 |
| F08 | `A/profile_summary.py`, `routers/preferences.py`, `reports.py`, `W/reports.py`, `routers/next_actions.py`, `practice_recommendation.py` | 画像按user/role/KB分桶，报告用正式事实，Memory独立；纠正同步LearningEvent投影 | 已修复且验证 | 保留profile/report推荐；D04补修正式统计来源 | profile_reports、metacognition_flow、tutor_profile及计划闭环 | 780e4e3e7636853d0c0832a621d6f3225a9503d9；画像TTL60秒保留；模型叙事不是统计或学习收益证据 |
| F09 | `A/routers/chat_attachments.py`, `tutor_attachments.py`, `W/tutor_recognition.py`, `C/parsing/*`, `storage.py`, `storage_minio.py` | Office附件仅验魔数、空/路径逃逸前缀可误删；确认并复用正式校验 | 已修复且验证 | 附件/KB统一Office解压界限；Local空/..及symlink拒绝；MinIO目录边界 | 34资源单元、48外围及22生命周期/附件回归 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；真实MinIO部署未连接；PDF/OCR质量未重新测 |
| F10 | `A/routers/teacher.py`, `admin.py`, `ops.py`, `feedback.py`, `answer_ratings.py`, `evals.py` | 当前PG角色保护已存在；eval任意golden路径/无jobid去重确认 | 已修复且验证 | API/Worker双侧路径约束、同KBjobid、取消杀子进程、异常输出不回显原文 | evals_teacher真实PG队列及final_resources路径测试；S1管理权限 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；不同KB最多受ARQmax_jobs约束，未真实重型评测压测 |
| F11 | `C/observability.py`, `gateway/recorder.py`, `mixin_replay.py`, `A/usage.py`, `W/retention.py` | PII默认指纹/记录模式生产拒绝已有；S5未知与实际attempt区分 | 已修复且验证 | S5账本状态、S6缓存unknown/子进程脱敏与receipt30天留存 | 65项保留/cache、S5真实Provider、S1生产检查 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；wallet ledger独立保留；外部供应商/WAL备份不承诺立即删除 |
| F12 | `F/lib/api.ts`, `auth-context.tsx`, `sse.ts`, `polling.ts`, `request-epoch.ts`, `F/app/chat/*`, plans/quiz/tutor 页面 | 跨标签auth epoch、request epoch/SSE/KaTeX边界已有 | 已完成无需改 | 保留前端，S6未增加功能 | S1 auth-refresh4项、780e4e3e7636853d0c0832a621d6f3225a9503d9ID3项；最终全Web由S7执行 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；浏览器全链路与多标签负载未实测 |
| F13 | `A/main.py`, `db.py`, `middleware.py`, `C/config.py`, `compose*.yml`, `deploy/*`, `alembic/versions/*`, `.github/workflows/ci.yml` | 正式配置Harness/Milvus，PG RLS与生命周期、CI容器已整改 | 已完成无需改 | 确认MilvusStore客户端按endpoint共享，探针不关闭在用共享client；无连接新增泄漏 | S2fresh正式安装/PG/RLS/SDK；S6静态与0051，S7全量 | ff061ca97cfb50dfe594a093d5d2e83e1c28ef53；未运行远端CI/部署、生产backup/restore及真实存量未验证 |

## 最终补修与延期/阻塞

- S7运维清单/夹具对齐：01543a3；真实ARQ共享ctx：14d41c9；旧共享缓存与Prompt指纹：538aae0；请求体解析前限量：175b206。均为本地真实提交，没有自动推送或部署。
- C01完整15题教材四路对比/真实BGE-M3顺序与并发P50/P95：缺冻结完整语料、索引receipt及完整qrels。真实Milvus功能已验证，不以三文档/固定向量代替教材质量。
- Agent消融控制样本完成但contract gate未过；Prompt候选promotion_eligible=false，保留旧正式策略，不宣称真实模型质量/学习收益。正式Guided由SDK/业务测试验证，原消融三模式不含Guided是评测覆盖边界。
- 增量Archive、pgvector、大规模跨实例公平/事件系统、分布式cache single-flight：无规模证据，已评估延期；不引入新架构。
- 真实MinIO、生产外部出网/部署/旧数据存量/备份恢复、完整浏览器多标签负载、磁盘不足与生产峰值内存：未执行，当前不宣称生产就绪。单条Memory删除不等同删除原聊天/供应商/WAL备份；已流式输出无法撤回。
- 历史backend=qdrant的PendingCleanup不会在正式Worker转为Qdrant运行；失败/重试记录保留，应在批准的离线冻结环境处理，不能直接标完成或删除旧索引。

学习优先顺序：L09→L10→L13→L14→L04→L06→L07→L11→L12→L29→L25→L26，随后其余链路。没有修改简历。


## 2026-12-15 唯一用户体验补修

| 项目 | 状态 | 实际证据 |
|---|---|---|
| Memory课程词表遗漏 | 已修复并部署 | 68ab406；当前课程优先、有界500，完整词表仍用于来源核验 |
| 精确KC被短名称误判歧义 | 已修复并部署 | f9f704c；真实模型提取、召回、纠正/删除通过 |
| Harness测试上下文8192覆盖 | 已移除 | 默认1,000,000 tokens；部署前后20/21条归档/状态/Pending哈希一致 |
| 工程回归 | 已验证 | 28项单元+真实PG；额外49通过，唯一Milvus环境失败随后真实服务器临时Collection复测1项通过 |
| 唯一用户主要学习流程 | 已体验 | 真实在线模型聊天/QA/Plan草案/出题/评分/复习/辅导/记忆/讲解/报告/反馈/导出；8项浏览器交互通过 |
| 未覆盖功能 | 保留边界 | 原Plan阅读任务未强制解锁；新草案未批准；未做管理员/教师提权、删号、清空历史、真实支付或全质量评测 |

运行镜像suwen-ai-backend:f9f704c，API/Worker一致、ready=ok。无需新增Schema迁移、重算教材向量或修改Runtime。详细命令、失败记录、最终表行数及成本见test-report新增章节。


## 0052 Schema清理完成

用户已授权删除无用结构。已在服务器删除7张旧表和4个无效列，head0052、API/Worker镜像8d45b6f、ready=ok。59张保留业务表数据哈希及22条Harness会话archive/state/pending哈希保持；用户/机构/课程/教材/正式Plan/BKT/FSRS/Memory均保留。

7项迁移与并发、38项单元、47项真实PG/Milvus业务回归通过。Schema仅移除明确废弃且无业务内容的结构和旧版本metadata，未删除仍有正式调用链的空表。完整删除清单、初次验证脚本失败与重试、测试命令、业务回滚边界见test-report和migration-and-rollback。


## 原生 MCP、Skill 与 Runtime 整改状态

此节更新此前“未接入 MCP”的历史状态，不改写原审计记录。当前实现保持唯一原生 Harness，
新接入标准 MCP 与六个官方 Skill，正常聊天/任务支持有界 idle 复用。

| 项目 | 实际状态 | 验证边界 |
| --- | --- | --- |
| SDK/Runtime 版本审计 | 完成，均为 0.2.2rc2 | 对照同版官方源码与真实可执行文件 |
| 标准 MCP Server / 原生 Client | 完成 | 独立标准客户端和真实原生 Client 均执行 |
| 六个原生 Skill / 按需加载 | 完成 | 真实 Provider、目录、tool-skill；未加载正文不全量注入 |
| Host/MCP/Native 双阶段授权 | 完成 | ID、精确参数、来源、代际、超时、输出、重放回归 |
| 常驻 Runtime / idle 归档 / 恢复 | 完成 | 回收、恢复、每轮状态重置，继续使用 PG 锁与 fencing |
| Memory/MCP/Compaction 失效 | 完成 | 真实 PG 撤销、偏好变更、旧代际写入、无关会话保留 |
| QA/Quiz/Tutor/Plan/协作/计费/BYOK | 回归通过 | 控制网关及真实 PG/Milvus；不代表全部真实模型质量 |
| 前端来源/Skill/压缩事件 | 完成 | Vitest、TypeScript、Next.js 生产构建 |
| Schema/历史用户数据 | 未修改 | head 保持 0052；仅临时测试库/集合 |
| 在线模型自主组合 | 未验证成功 | 一轮现有在线模型 smoke 在 180 秒后超时 |
| 服务器部署 | 本轮未执行 | 只提交源码与部署配置；现有服务保持原版本 |

完整调用链、实测命令、失败和遗留边界见 architecture、development 与 test-report 的新增节。


## bb7a1ea 审查补修状态

| 审查点 | 状态 | 验证 |
| --- | --- | --- |
| context/Compaction 重名导致 QA KeyError、任务进度被吞 | 已修复 | 原版本真实复现失败；修复后两个 SSE 消费者六轮原生压缩正常结束 |
| ARQ MCP 到期复习/学习日历缺少 Redis 时钟 | 已修复 | 真实 ARQ Worker + Native MCP + 共享虚拟时钟通过 |
| Runtime 全局锁内等待验证和进程关闭 | 已修复 | 快照核对、锁外I/O、容量保留、取消与复用竞态回归 |
| Host/MCP 双重通知 | 已修复 | 一组生命周期，保留可信 delta 和经 PG 校验的引用卡片 |
| jsonschema 直接依赖 | 已补齐 | 构建及现有固定版本验证 |
| 原在线 smoke 的180秒超时根因 | 未确认 | 不依据推测增大超时，不重试付费模型 |
| cpu1 部署、Schema/历史数据变更 | 本轮未执行 | DB head仍0052，无破坏性操作 |

1194项单元测试、真实 PG/ARQ/原生 SDK 回归及静态/文档检查通过。具体范围、skip、
原版本失败和部署边界见 test-report 的 bb7a1ea 审查补修节。


## 最新在线验证与服务器状态

| 项目 | 当前状态 | 实际验证 |
| --- | --- | --- |
| 原生在线模型 + Skill / MCP | 通过 | 本机真实在线smoke48.11秒；cpu1同用户自主工具调用完成 |
| 历史180秒超时根因 | 未确认 | 本轮未复现；新增逐调用安全计时，未增大超时 |
| cpu1 API / Worker / Web | 已部署 | 源码与镜像054859c78f0e；ready与Web代理200 |
| 原生会话跨进程恢复 | 通过 | 正式API恢复验证API归档，相同Native Session ID与代际 |
| 教材问答与引用 | 正向通过、保留负例 | oneOf正式问答3引用；无职责原文的MCP问题资料不足拒答 |
| 旧数据 / Schema / 资源配额 | 保留 | 12组业务表、23条旧归档哈希一致；0052；没有CPU/内存硬限额 |
| 付费模型成本 | 如实记录 | 六次新版本HTTP案例28次actual物理调用，0.718452元供应商用量成本 |

旧阶段表的未部署/未成功状态保留为历史记录；当前状态、命令、回滚与证据详见
[native-live-deployment.md](native-live-deployment.md)。不声称历史故障已确定根因或全业务真实模型质量已覆盖。
