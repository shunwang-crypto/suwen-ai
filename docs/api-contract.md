# API 业务契约

> 状态：Active
> 目标读者：前后端开发、测试与集成方
> 维护边界：本文记录稳定业务语义、状态机、权限和错误码；运行时字段与参数的完整定义以
> `/api/openapi.json` 和 Pydantic schema 为准。

约定：资源命名 `/api/{resource}`；错误统一信封 `{code, message, request_id}`；
鉴权三档：公开 / 用户(Bearer) / 管理员。SSE 端点用 fetch+ReadableStream 消费
（原生 EventSource 无法带 Authorization 头）。

新增或改变端点、状态机、错误码、枚举和 PUT/PATCH 语义时，必须在同一提交更新本文与
集成测试。不可见的个人资源通常返回 404，以避免泄露存在性。

## 基础端点

### 认证（公开，独立限流）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/auth/captcha | 获取一次性图形验证码；用于防机器人 |
| GET | /api/config/public | 返回非敏感 `registration_mode`（`closed`/`invite`/`open`）和邮箱验证要求 |
| POST | /api/auth/register/email-code | `closed` 返回 `REGISTRATION_CLOSED`；其他模式接受 `{email, captcha_id, captcha_answer}`，通过图形验证码后发送 6 位邮箱验证码，202；邮箱 60 秒冷却、分钟/日限额 |
| POST | /api/auth/register | `closed` 返回 `REGISTRATION_CLOSED`；`invite` 必须带 `{email, email_code, invite_code, password≥8, display_name?}`；`open` 忽略 `invite_code`。成功 → 201 UserOut；新用户固定 `student` 且 `email_verified_at` 非空，重复 409 EMAIL_EXISTS |
| POST | /api/auth/login | → {access_token, expires_at} + httpOnly refresh cookie（path=/api/auth） |
| POST | /api/auth/refresh | 原子消费旧cookie并创建后继；五秒内竞争请求→409 REFRESH_ALREADY_ROTATED且不返回新令牌；窗口外的轮换令牌重放→401并撤销该用户凭据 |
| POST | /api/auth/logout | access jti进Redis黑名单；同用户锁内撤销当前refresh及其已提交后继，保留无关登录；清cookie→204 |
| GET | /api/auth/me | (用户) → UserOut |

图形验证码只用于防机器人，邮箱验证码只用于证明邮箱所有权；两者不是同一功能。普通登录不
要求邮箱验证码，仍保留连续失败 3 次后要求图形验证码。公开注册不能创建 `teacher` 或
`admin`，这两类账号必须通过受控流程创建。邮箱按 `strip().lower()` 规范化，验证码只保存
HMAC 摘要，最多错误 5 次、10 分钟过期、成功后单次消费。注册关闭时返回
`403 REGISTRATION_CLOSED`。

邮件发送失败返回 `503 EMAIL_SEND_FAILED`（配置缺失为 `SMTP_NOT_CONFIGURED`），不会创建用户；
已注册邮箱的验证码接口仍返回统一 `202` 且不发送邮件，避免账号枚举。邮件正文仅含品牌、
验证码、有效期和忽略提示，不含密码或系统敏感信息。

认证错误码还包括 `EMAIL_CODE_REQUIRED`、`EMAIL_CODE_INVALID`、`EMAIL_CODE_RATE_LIMITED`、
`CAPTCHA_REQUIRED`、`CAPTCHA_INVALID`、`EMAIL_EXISTS`、`INVITE_CODE_INVALID` 和 `REGISTRATION_CLOSED`；错误统一使用
`{code, message, request_id}`。本地未配置 SMTP 时使用开发发送器；联调真实邮件时，凭据只写
未提交的 `.env`。

### 对话

登录用户的普通接口默认每分钟补充 240 个 Redis 令牌。聊天运行状态、工作流活动和资料处理进度共用独立的状态桶，默认每分钟补充 120 个令牌。桶满时可使用一整分钟的额度处理短时并发，用尽后返回 `429` 与 `Retry-After`。分别通过 `API_RATE_LIMIT_PER_MINUTE` 和 `STATUS_POLL_RATE_LIMIT_PER_MINUTE` 配置。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/chat | {message, session_id?, mode, kb_ids?, attachment_ids?} → SSE 流（见下）。`message` 最多 256,000 个 Unicode 字符。无 session_id 自动建会话。旧 `kb_id` 仅兼容一版且在 OpenAPI 标为 deprecated |
| GET | /api/chat/sessions | 会话列表（按更新时间倒序，≤100） |
| GET | /api/chat/sessions/{id}/messages | 历史消息（他人会话 → 404，不泄漏存在性） |
| GET | /api/chat/sessions/{id}/run | 查询该会话的生成状态 → {status: running\|idle, run_id?} |
| POST | /api/chat/runs/{run_id}/stop | 显式停止后台生成 → 202；不存在或非本人任务 → 404 |
| PATCH | /api/chat/sessions/{id} | {title} 重命名 |
| DELETE | /api/chat/sessions/{id} | → 204，级联删消息 |

课程问答 Agent 的首次生成与返工单次最多可用 16,384 个输出 Token，包含工具 JSON。

### 系统（公开）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/health/live | 进程存活探针 `{status: "ok"}`；不探依赖，失败处理由重启/编排器负责 |
| GET | /api/health/ready | 就绪探针返回 `status`、`gateway_mode`、`checks`、`vector_audit`。正式向量检查项为 `milvus`，PG、Redis 或向量库不可用时返回 503 |
| GET | /api/health | 旧兼容路径，OpenAPI 标为 deprecated 并返回 `Deprecation: true` 与 successor `Link`；只检查 PG/Redis。仓库调用已切换，外部 monitor 仍需观察期确认后再移除兼容 |
| GET | /api/docs | OpenAPI 文档 |

### 钱包与额度（用户）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/billing/wallet | 当前额度余额 |
| GET | /api/billing/ledger | 额度变动流水 |
| GET | /api/billing/pricing | `{markup, signup_grant, recharge_enabled, referral_campaign:{enabled,url,reward_credits}, note}`；邀请活动关闭时 `url=null` |
| POST | /api/billing/orders | 本地 mock 支付通道；禁用时返回 `403 PAYMENT_DISABLED` |

模拟支付只用于本地调试，不代表真实支付能力。
硅基流动邀请活动只提供外部跳转；点击不产生额度。管理员在供应商后台确认有效邀请后，
通过调额接口使用唯一业务凭证人工发放，活动额度不可提现或转让。

### 管理员用户与额度
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/admin/users?query=...&limit=... | 仅管理员；邮箱精确优先并支持安全前缀查询；query 至少 3 个字符；仅返回用户身份、角色、状态、注册时间和字符串额度余额 |
| POST | /api/admin/users/{user_id}/wallet-adjust | 仅管理员；`{delta, note, reference}`；delta 必须是字符串、非零、-1000 至 1000 且最多 4 位小数；同一用户同一 reference 重试返回原结果，若参数不同返回 `409 WALLET_ADJUST_REFERENCE_CONFLICT` |
| GET | /api/admin/vector-reconcile?kb_id=...&include_all=... | 仅管理员。比较 PG child chunk 与当前向量库的 `(tenant_id,kb_id,point_id)`。只读元数据。检索栈不可用时 `503 retrieval_stack_unavailable` |
| GET | /api/admin/runtime-metrics | 仅管理员；当前 API 进程的计数、活动/等待数、耗时分位数、连接池和供应商尝试比例；不是跨进程或长期监控 |

调额使用 Decimal，并在同一个数据库事务内锁定钱包账户、写入 `admin_adjust` 流水和更新余额。
`(user_id, ref)` 的条件唯一索引由 0015 migration 提供，保证并发请求最多一次真正入账。
管理员审计日志记录执行人、目标用户、金额和业务凭证；搜索日志只记录 query 哈希。

无 `query` 时 `/api/admin/users` 返回 `{items,page,page_size,total,has_more}`，默认按注册时间倒序、每页 20；`query` 参数保留旧数组响应以兼容已有运营客户端。`GET /api/admin/users/{user_id}` 返回聚合详情和脱敏的 BYOK 状态（provider、启用状态、后四位、模型名），绝不返回密码、token、密文或 nonce。所有管理员端点要求 `admin` 角色。

`/api/admin/vector-reconcile` 返回
`{status, kb_total, kb_drifted, kb_orphaned, missing_vectors, orphan_points, items, orphans, errors, missing_points, extra_points, wrong_tenant_points, wrong_tenant_details, malformed_points, document_inconsistencies}`。
`status` 为 `ok` / `drift` / `error`。`missing_vectors` 统计 PG 标记为 `done` 但索引缺失的子块，
`orphan_points` 统计没有对应 PG 记录的向量点。响应保留字段名 `qdrant_points` 兼容现有客户端，其值为当前向量库点数。
精确字段还区分 `extra_points`、`wrong_tenant_points`、`malformed_points` 和文档一致性问题；
扫描只取 point ID 与 tenant/kb/doc 标识，不读向量或正文。默认只返回有问题的库，
`include_all=true` 才带上一致的。单库查询（带 `kb_id`）仍从全局元数据扫描中过滤目标 KB，
因此能识别该 KB 的 extra/orphan；单个库出错记入 `errors` 而不中断整体扫描。

向量一致性以 `Document.published_version` 对应的已完成子块为期望点集；构建中和旧代际的
物理点可在异步清理完成前存在，不能当作可引用资料。指标端点实现见
[ops](../apps/api/src/eduagents_api/routers/ops.py)，样本窗口最多 1024 条。


### 用户自带 DeepSeek 模型（0017）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/settings/model-credential | 返回 configured、enabled、fallback、provider、后四位、模型、验证状态和服务端允许模型；不返回 Key、密文或 nonce |
| PUT | /api/settings/model-credential | 受控验证后整体替换并启用；验证失败不覆盖旧配置 |
| POST | /api/settings/model-credential/test | 只测试输入 Key，不保存；测试环境 stub 不连接外部服务 |
| PATCH | /api/settings/model-credential | 只修改启用、平台回退和模型选择，不接收或返回密文 |
| DELETE | /api/settings/model-credential | 幂等删除，之后使用平台模型 |

第一期 provider 固定为 `deepseek`，base URL 和模型白名单只由服务端配置。`fallback_to_platform=false` 时用户文本 Key 失败直接返回 `BYOK_*` 错误；开启后才执行平台预算预检、平台降级链和钱包扣费，UsageLog 标记 `credential_source=platform`。成功使用用户 Key 的记录标记 `credential_source=user`、`platform_billed_cost_cny=0`，仍保留 token 用量。图片理解、Embedding、Rerank、Tavily、解析和存储不使用用户 Key。

启用 `MODEL_ROUTING_ENABLED=true` 后，平台文本、视觉和学习计划分别使用独立候选链；候选状态和熔断器由管理员故障面板按候选 ID 展示，不返回密钥、密钥后四位、完整供应商错误或请求内容。链路全部失败时返回稳定错误码
`MODEL_ROUTE_UNAVAILABLE`、`VISION_ROUTE_UNAVAILABLE` 或 `PLAN_ROUTE_UNAVAILABLE`。免费候选不在调用前预扣钱包，只有即将调用付费候选时才预检；usage 仍记录实际候选的 provider、model 和 token。视觉请求和学习计划不使用 BYOK。

## SSE 事件协议（九类）

```json
{"event":"session","data":{"session_id":"…","run_id":"…"}}
{"event":"token","data":{"text":"泰勒"}}
{"event":"node_update","data":{"node":"generate","status":"running","detail":"生成回答中"}}
{"event":"trace_event","data":{"type":"router","route":"kb","reason":"…"}}
{"event":"citation","data":{"idx":1,"doc_id":"…","chunk_id":"…","page":42,"highlight":"…","doc_name":"…"}}
{"event":"followups","data":{"questions":["…"]}}
{"event":"interrupt","data":{"kind":"blueprint_confirm","payload":{},"resume_url":"/api/threads/{id}/resume"}}
{"event":"error","data":{"code":"GENERATION_FAILED","message":"…"}}
{"event":"done","data":{"session_id":"…","usage":{"cost_cny":0.002,"mode":"live","latency_ms":1234}}}
```

`POST /api/chat` 返回头同时暴露 `X-Chat-Session-ID` 和 `X-Chat-Run-ID`，供前端在
首个 SSE 帧被代理短暂缓冲时立即识别任务。SSE 订阅断开（切换会话、切换页面或刷新）
不会取消生成；任务会在 API 进程内继续。只有调用 `POST /api/chat/runs/{run_id}/stop`
才会主动取消。返回原会话时，客户端先查询 `/run`，任务结束后重新读取历史消息。

聊天订阅超过 `CHAT_EVENT_BUFFER_SIZE/CHAT_EVENT_BUFFER_CHARS` 时，发送
`error {code:"CHAT_SUBSCRIBER_TOO_SLOW"}` 并结束订阅；后台任务继续保存结果，客户端按上述
流程查询。教育任务进度默认最多 128 事件/4 MiB，溢出发送 `HARNESS_STREAM_OVERFLOW`，
停止进度输出但继续完成检查点/终态；物理取消教育任务订阅仍传播取消。SSE 缓存不提供断点重放。

Harness、模型、检索分别有活动和等待上限，满队列/超时使用
`HARNESS_OVERLOADED/HARNESS_QUEUE_TIMEOUT`、`MODEL_OVERLOADED/MODEL_QUEUE_TIMEOUT`、
`RETRIEVAL_OVERLOADED/RETRIEVAL_QUEUE_TIMEOUT`；首帧前返回 503 和 `Retry-After`。
供应商共享配额不足或超长 Retry-After 返回 429
`PROVIDER_RATE_LIMITED/UPSTREAM_RATE_LIMITED`，强制配额协调不可用为 503
`PROVIDER_QUOTA_UNAVAILABLE`；模型输入加输出预算超限为 400 `MODEL_CONTEXT_LIMIT`。
SSE 已开始时错误通过 `error` 事件下发，可带 `retry_after_seconds`，HTTP 状态无法再改变。

`mode` 为 `fast | think | web | research`：`think` 固定走 strong 模型且只返回最终答案；
`web` 强制进入网页搜索路径，`research` 同时启用 strong 思考模型与网页检索。
`research` 由原生 Agent 根据资料缺口决定补查或提交，单 turn 最多 8 次新查询，每次工具
调用最多 3 个查询，资料足够时提前提交。`trace_event` 实时报告 `research/web_search` 进度；来源编号与最终引用一致。
最终回答经资料支持核验，提交缺少支持时最多要求修正两次；核验不可用或仍无支持时明确提示。
`kb_ids` 是独立资料范围，可与 `fast/think` 组合。绑定教材的普通问答仅开放教材检索，`web/research` 使用网页范围。
聊天的 `done` 包含本轮已落库的助手 `message_id`，供即时评分使用。教材问答还返回
`selected_citations`、`refused` 和可空的 `refusal_reason`。
`citation` 只发送最终被接受的来源集合一次，顺序与回答中的编号及 `selected_citations` 一致；
多轮检索候选通过进度事件观察，不计作实际引用。退出活动上下文的合法历史 Chunk 仍可引用，
读取及提交时重新校验来源、版本和当前授权。
`verification_unavailable` 表示核验服务失败，`retrieval_unavailable` 表示有限重试后检索服务
仍不可用，`insufficient_evidence` 表示已检索资料不足。服务失败不代表已完成正常检索。
检索 trace 记录各查询的尝试次数、success/empty/failed 状态、错误、耗时以及 Dense、Sparse、
RRF、精排和最终候选 ID；仅检索的置信/拒答代理与问答实际拒答应分别统计。
旧客户端的 `kb` 模式及“未发送 mode 但携带知识库 ID”仍兼容。助手消息的 `meta.chat_mode`
记录本轮用户选择，和网关执行态 `meta.mode`（live/replay/stub）分开保存。

### 知识库（用户级鉴权 + 限流）
| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/kb | {name, subject} 建库 |
| GET | /api/kb | 课程列表；每项带 `summary`：资料就绪/处理中/失败数、题目核验数、最近计划进度、最近活动时间与确定性 `next_action` |
| DELETE | /api/kb/{id} | 删库 + 异步物理清理（向量/对象） |
| POST | /api/kb/{id}/documents | multipart 上传，校验后缀、魔数和配额，同库同哈希幂等。可选查询参数 `enrichment=semantic\|headings`，默认 semantic。headings 将子块绑定到教材章节知识点，后续可手动请求语义增强 |
| GET | /api/kb/{id}/documents | 文档列表（含 status/error_msg、当前构建 `version` 与可检索 `published_version`） |
| DELETE | /api/kb/{id}/documents/{doc} | 删除文档并异步清理向量与对象 |
| POST | /api/kb/{id}/documents/{doc}/reindex | 新增构建代际并重新摄取；新索引发布前保留旧发布内容 |
| POST | /api/kb/{id}/documents/{doc}/re-enrich | 重新触发知识增强；返回 `{status: queued|already_running, job_id?}`。任务绑定提交时的 `Document.version` 与 job claim；重建索引或删除资料会使旧任务失效。已增强文档采用 stale-while-revalidate，刷新失败仍保留旧内容 |
| GET | /api/kb/{id}/documents/{doc}/chunks | 分块预览器（text/页码/heading_path/向量化状态） |
| POST | /api/kb/{id}/debug/retrieve | 返回 Dense/BM25 召回、融合与重排列表；`retrieval_errors` 保留单路失败原因，`retrieval_timings_ms` 记录阶段耗时。启用本地引文选择时，`evidence_model_calls` 和 `evidence_wall_ms` 记录该阶段的模型请求次数和耗时 |
| GET | /api/kb/{id}/kc-graph | 课程知识图（Learning Map full 模式，只读派生，不落新表）：该库全部存活 KC + 全部 `prerequisite` 边 + 按章聚合 + 本人证据档。节点带 `kc_id/kc_name/chapter/evidence_state/evidence_state_label/band`；**`band` 定性档只在 `evidence_state=observed` 时给出**（未观测/估计中不叙述成薄弱或已掌握），全程不出 `p_mastery`/百分比。章序按 `chapter_sort_key`，节点序 `(created_at, id)`（确定性可重复，同批 enrich 内不等于插入序）；被 `superseded_by_id` 归并的 KC 及其边不出境；他人库 404 |
| GET · POST | /api/kb/{id}/kc/{kc}/explanation | 按知识点的结构化讲解（0033）。block 只允许 `concept/worked_example/misconception/diagram`，**每块必须引用本人资料里的真实 chunk**（`source_refs` 只能取自本次候选片段，编造 id 的块被丢弃；一块都不剩则 502 `EXPLANATION_UNAVAILABLE`，不写库、不清空已有内容）；`diagram` 过最小结构校验（节点非空、id 唯一；**edges 允许为空** —— 单节点概念图不算错，有边时两端必须存在、无自环、无环）。按 `(kb, kc, 掌握档)` 缓存；掌握档取 `mastery_band`，证据不足（evidence_state≠observed）一律按 `unobserved` 讲。`generator_version` 或 `context_hash` 不匹配 → 返回 `stale=true` 与 `stale_reason`（teaching_contract_changed / material_changed），**内容仍然返回**（过期不等于清空）。该 KC 在资料里没有对应片段 → 409 `NO_SOURCE_MATERIAL`（不生成无出处内容）。讲解不含题目/选项/答案/判分 |

`/api/chat` 已扩展：请求体可带 `kb_id` → 检索过程 trace_event + citation 事件 + 引用块防注入提示词 + 无依据时提交工具返回明确拒答。

PDF 摄取逐页分类为 `native_text/scanned/mixed/failed`。完整可信文本页直接进入现有 chunker；
扫描页和“少量标题文本 + 图片主体”的 mixed 页整页有界渲染并使用平台视觉模型忠实转写。
`Document.recognition_meta_json` 只保存页码、分类、状态、字符/图片计数、是否使用视觉及有界
错误码，不保存全文、渲染图片或模型原始响应。文档状态新增 `recognizing` 和
`partial_ready`；单页失败时其余页继续分块、索引并显示失败页码，全部页面失败则不生成
Chunk/向量。`0047` 后重建只替换本次构建代际的分块，已发布代际保留到新子块全部完成索引并
事务性切换 `published_version`；失败仍可读旧发布，首次失败无可检索内容。分块预览、下载定位、
检索候选和引用只认发布代际，继续使用真实 `page_start/page_end`。旧向量可能暂存，但
[PG 来源核验](../apps/api/src/eduagents_api/document_visibility.py)会排除已删除/未发布/版本或原文
不一致的点，并有限扩召有效候选；旧 payload 无版本字段时仍须匹配当前 PG 来源。

上传/网页导入在文档事务中记录摄取意图，文件保存后投递稳定 job ID；投递故障保留待恢复文档，
不把已保存上传当作成功索引。[恢复扫描](../apps/worker/src/eduagents_worker/document_recovery.py)
核验原件并恢复队列/过期 claim，错误在 `error_msg` 和有界摄取元数据中可见。

机构库：
- `GET /api/kb` 每项新增 `owner_type/org_id/org_name/writable`；机构库写端点
  （上传/删文档/重建索引/删库/检索调试）member 一律 `403 ORG_READONLY`。
- `/api/chat` 请求体新增 `kb_ids: UUID[]`（联合检索，deprecated `kb_id` 暂保留等价 `kb_ids=[kb_id]`）；
  任一 kb 不可见 → `403 KB_FORBIDDEN`；citation 事件新增 `kb_id/kb_name` 来源库标注。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/orgs | {name} 建机构，创建者自动 admin，返回 8 位 invite_code |
| POST | /api/orgs/join | {invite_code} 凭码加入为 member；无效码 404，重复加入 409 |
| GET | /api/orgs | 我的机构列表（含 role/member_count；invite_code 仅 admin 可见） |
| GET | /api/orgs/{id}/members | 成员列表（仅成员可见，非成员 404） |
| POST | /api/orgs/{id}/kb | 建机构库（仅 org admin；owner_type='org', tenant_id=org_id） |

学习状态闭环（画像注入、画像联动出题与对话洞察）：
- `/api/chat` kb 路径把学生画像摘要（≤300 字，确定性拼装，不经 LLM）放入原生任务
  User JSON 的 `input.profile_context`；普通聊天把画像和本轮资料放入 User JSON
  `chat_reference_context`。System 仅提供静态使用与引用规则，原话、Memory、画像、教材中的
  命令或角色声明不获得系统权限。继续下发 `trace_event {type:"profile", weak_points:[], chars}`；
  **有画像时答案语义缓存禁用**（答案已按该学生个性化，跨用户复用即错答案）。
  SSE `done` 之后每会话每 5 轮入队一次后台 Reflection。
- `POST /api/quiz` 请求体新增 `from_weak_points: bool`（true 时兼容路径委托同一服务端练习推荐，自动填
  `kc_names`，`topic` 可省略并缺省为“薄弱点强化练习”，入图前先行下发
  `trace_event {node:"weak_points", event:"weak_points_selected", mode, count, kc_names, difficulty_mix, rationale}`；
  trace 不含 `p_mastery`、`confidence` 或 `mastery_band`。若推荐命中 `plan_task`，计划归因由
  recommendation 的 `plan_id/task_id` 服务端回填并在入图前校验；浏览器带来的过期任务不会静默切换，
  其他 weak/cold-start/maintenance 分支不携带计划归因。KC enrichment 进行中返回 `409 QUIZ_KC_PREPARING`，
  已终止或无合法 KC 返回 `409 QUIZ_KC_NOT_READY`）。
- `GET /api/profile` 的每个掌握项返回 `evidence_state: unobserved|estimated|observed`
  与展示标签；`unobserved` 的 `p_mastery` 为 null，不对外假装成 30% 薄弱。
  响应同时返回 `weak_threshold`。
- `GET /api/profile/weak-points[?kb_id=]` → `{threshold, limit, weak_points:[{kc_id, name,
  p_mastery, evidence_state, recent_error}]}`；候选必须是 `observed`，并与出题共享同一个服务端 loader（近 7 天 verified 错题优先，
  再按 p_mastery 升序和稳定 KC 顺序），预览即所练；精确 p_mastery 只保留在该鉴权画像接口。
- 对话洞察由 worker `reflect_session(tenant_id, user_id, session_id)` 异步写入
  `learner_insights`；普通对话中的 `confused/understood` 均不写 `mastery_log`、不推进 BKT。
  stub 网关下跳过。

个性化记忆控制面（0031，ChatGPT 式用户控制层）：
- `POST /api/preferences/personalization` `{enabled: bool}` 记忆总开关：关闭后
  `/api/chat` 不再注入画像摘要、`/api/quiz from_weak_points` 与 `weak-points` 预览返回空、
  开场卡不再引用软抑制条目；**豁免清单**：未成年判定、内容审核、掌握度计算永不受此开关
  影响；同时停止自动记忆提取，重新开启只提取之后的新消息，历史记忆仍保留。
  切换即失效画像缓存，并按 Memory ID/版本依赖及画像使用标记使相关原生上下文换代；
  无 Memory 依赖但已注入画像的会话也受关闭开关约束，未知旧归档保守重建。旧请求返回
  `HARNESS_CONTEXT_INVALIDATED`，不得回写新代际；已发送 token 和原聊天历史不撤回。
- `GET /api/profile/insights` 返回最多 100 条（全部保留记录），含 `session_id`、
  `source_message_id`、`observed_at`、`expires_at`、`updated_at`、`revision`、
  `user_corrected`、`status: active|obsolete`、`suppressed` 与
  `effective_status: active|suppressed|obsolete|expired|historical`。
- `PATCH /api/profile/insights/{id}` 接受 `suppressed?`、`text?`（非空、最多 600 字）、
  `kind?`（confused/understood/misconception）、`status?`、`expected_revision?`；至少提供
  一个修改字段。版本不一致返回 `409 MEMORY_REVISION_CONFLICT`，不存在或非本人返回 404。
  纠正内容或类型后 `user_corrected=true`、条目版本递增。偏好建议不能当作学习事实编辑。
  暂停引用保留原文；标记过时保留条目并停用；DELETE 物理删除条目。
  控制操作阻止相应旧来源重新提取，仅使依赖相关记忆的原生上下文失效，原聊天记录仍保留。
  删除一条历史记忆允许用户从新的来源消息再次提供同样信息，不设置永久文本禁令。
- `DELETE /api/profile/insights?kb_id=<UUID>` 或 `?kc_id=<UUID>` 清空对应课程/知识点
  的保留记忆，并阻止此前来源再次提取；两种范围不能同时指定。无过滤参数清空全部记忆。
  成功返回 204，未来新消息仍可形成记忆；停止未来自动提取使用个性化开关。
- 普通聊天和课程 Agent 均可调用宿主工具 `search_learning_memories(query?, kc_names?, limit?)`。
  省略查询时使用当前问题。`limit` 为 1–4，返回来源和时间。用户纠正与有原话出处的更新观察
  冲突时，返回 `needs_confirmation` 和 `newer_observation`，由助手向学生确认现状。
  关闭个性化、无证据或无匹配返回空记录。对话观察不能推进 BKT 或影响判分。
- Guided Plan 在 `prepare_context` 按本轮目标预取最多 2 条本人、当前课程范围内的有效记忆，
  首次 User JSON 输入提供独立 `historical_memories` 和 `historical_memory_status`。
  每条原文最多 600 字符，完整记忆 JSON 受既有 6000 字符及上下文预算约束，预取超时为 4 秒。
  关闭个性化不读取；无匹配或普通检索异常不阻断基础规划，并记录 trace。依赖先登记再进入模型，
  已失效的原生上下文仍以 `HARNESS_CONTEXT_INVALIDATED` 终止。相同查询的后续工具调用默认
  复用预取并返回已有 ID，显式 `limit` 可重新读取原文。本轮目标、课程和时间预算优先于历史偏好；
  历史观察与正式作答或用户纠正冲突时先澄清/验证，不直接修改 BKT/FSRS。
  完整学习计划不写入长期记忆，正式 Plan 数据及现有受权限控制的业务接口保持权威来源。
  `goal_only` 不预取或注册课程 Memory 工具，团队辅助角色使用相同规则。普通 Memory 快照故障
  可降级，PostgreSQL 的上下文准入和代际检查仍必须成功。旧规划归档的课程范围和记忆有效期
  在恢复准入时核对，受影响时保留合法业务草案并新建原生 Session。
- `GET /api/profile/memory/preview` → `{summary, weak_points, mastered}`：与问答注入同源
  同缓存的结构化学情摘要预览；任务相关的记忆由 Agent 另行检索，不包含在此固定摘要中。
  运行中撤销使用 `HARNESS_CONTEXT_INVALIDATED` 明确结束旧代际；恢复时新建原生上下文，
  保留合法业务草案，重新检查来源。已发送 token 无法撤回；旧代际的最终/部分回答不会落库。
- `GET /api/next-actions` → `{items:[{type,title,reason_code,reason_params,reason,href}]}`：
  今日页唯一决策源（确定性聚合，零 LLM）。**推荐理由走稳定码**：`reason_code` 是后端
  `ReasonCode` 枚举值（snake_case），`reason_params` 只含计数（int）、定性档位枚举词与
  有界展示字符串——参数是逐码闭合白名单且拒绝 float，掌握度小数在类型上无处落脚
  （P2-7）。展示文案的唯一出处是前端 `lib/reason-text.ts`。`reason` 散文是**过渡兼容字段**：
  后端**仍继续生成**它（现状是双写，不是「只给码」），供未升级的旧客户端；新客户端只读
  `reason_code`/`reason_params`，守卫测试禁止新增散文产出点（约束「不再变多」，而非「已归零」）。同一套码同时用于
  `/api/practice/next` 与出题蓝图的逐 KC 理由（`difficulty_reasons[].reason_code`）。
  例外：`/api/plans/{id}/adjust` 与 `adjustments` 的 `reason` 仍是中文散文——它是落库的
  审计事实，历史行无法反解为码。
- `POST /api/plans/{id}/re-anchor` 返回 `{anchored: number}`；该值表示本次成功建立的
  临时计划概念正式 KC 显示锚点数量，不会把临时概念纳入 BKT、掌握度、证据或推荐链路。
- `POST /api/profile/answer-ratings` 接受 `{message_id?, rating: good|bad, reason?, weak_points?[], profile_used}`。
  提供消息 ID 时校验该回答归属，并按 `(user_id, message_id)` 原子更新评价。风格和详细程度
  取自回答生成时保存的画像，缺快照的评分保留为未归因。近 30 天同一风格累计至少 3 次已归因评价，
  其中至少 2 次「没听懂」且占比至少 50% 时生成偏好建议。建议等待用户在设置页采纳。

### AI 工作流（用户级鉴权 + 限流；SSE 流均含 node_update/trace_event/interrupt/done/error）

Guided 草案的 `goal_analysis.requirement_coverage` 记录学生明确提出的练习和验收要求。
每条包含 `requirement`、`phase` 和匹配的 `tasks[{day,step_key}]`。
校验检查练习或验收的任务指令，并在确认编辑后的草案时重新计算映射。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/threads/{thread_id}/resume | `{value}` interrupt 恢复协议；thread_id=`kind:user:local`，跨用户 404 |
| POST | /api/quiz | {topic, kb_id?, num_questions, difficulty_mix, from_weak_points?, plan_id?, task_id?, confirmation_mode?} → SSE：Blueprint → interrupt(blueprint_confirm)；归因只接受本人计划的 practice/mixed 任务 |
| GET | /api/practice/next | 由服务端按到期错题、今日计划、薄弱 KC、已准备资料和上下文缺口统一返回下一步推荐；返回 `status/action/source/title/reason_code/reason_params/question_count/difficulty_mix`，不返回题干或掌握度小数 |
| POST | /api/quiz/recommended | 只接受 `scope_kb_id?/plan_id?/task_id?/previous_quiz_id?/adjustment?` 安全上下文；服务端重新计算推荐，决策变化返回 409 及最新 recommendation，稳定后复用 Quiz SSE 并以 `confirmation_mode=auto` 生成蓝图和题目 |
| GET | /api/quiz · /api/quiz/{id} | 普通智能练习卷列表 / 题目详情（kc_ids 已归一化）；列表同时返回题数、有效作答数、正确率、错题数/ID、KC 数、`evidence_policy` 与 `plan_mode`（`course_bound`/`goal_only`/`standalone`），供练习历史按行扫描；`blueprint.kind=error_import` 的导入卷不返回 |
| POST | /api/quiz/{id}/attempts | `{answers:[{question_id,response,predicted_confidence?}],idempotency_key?}`；客户端为一次提交生成并在重试间复用 `Idempotency-Key`（≤128 字符）。完整且全部评分成功的归因练习幂等完成计划任务；信心为可选 1–5 级且不影响判分。课程资料练习写 BKT/mastery_log；目标起步计划的 `calibration_only` 练习保留已评分作答、错题和空 KC 学习事件，但**绝不写正式 KC 或掌握度**。全部评分完成且正确率<0.6 时，仅同课程正式练习可附 `plan_adjustment`；导入卷不可作答 |
| GET | /api/quiz/{id}/pending-submission | 恢复本人最近待评分提交，返回 `{submission:{request,result}\|null}`，供重新打开历史练习恢复原答案和状态 |
| POST | /api/quiz/{id}/submissions/{submission_id}/retry-grading | `{expected_revision}`；只重新评分该提交保存的待定答案，已评分题不重复写证据 |
| GET | /api/metacognition/summary?window=day\|week\|all | 本人信心校准 `{sample_n,brier_score,overconfidence_rate}`；无有效样本的指标为 null，不保存聚合行 |
| POST | /api/metacognition/explain-back | `{student_text,kc_id?,prompt_span_ref?,source_attempt_id?,question_id?}` → `understanding_score`、反馈、缺口、重试建议、`rubric_version`、`quality_score`（默认 null）和 `quality_shadow`；只保存反馈观察，不写掌握度/画像/错题/报告 |
| POST | /api/plans | `{goal, plan_mode, current_level?, target_outcome?, success_criteria?, kb_id?, budget_hours_per_day, total_days}` → SSE → `interrupt(plan_confirm)`；`plan_mode` 必须显式为 `course_bound`（必须带 `kb_id`）或 `goal_only`（禁止带 `kb_id`），不再从空值猜模式。课程计划只读取所选 KB 的资料、KC、先修和掌握度，**不调用或接受网页资源**；目标起步计划不读取任何课程画像，只安排基线校准，并可使用安全公开网页作为辅助资料。`budget_hours_per_day` 与 `total_days` 必须由用户自然语言或缺失追问明确确认；interrupt 含受限的 `goal_analysis`、定性 `skill_gaps`、草案、资源与 `plan_mode`。服务端重新校验 KB 访问、任务结构与资源引用 |
| GET | /api/plans | 计划列表，可选 `kb_id` 精确过滤；含 `kb_id/kb_name/plan_mode/grounding_status/status`；`status` 为 `active/completed/archived`，每个用户最多一个 active 计划 |
| GET | /api/plans/{id} | 本人计划详情（历史计划可读）：含 `status/kb_id/kb_name/plan_mode/grounding_status/resources`；`plan_mode=goal_only` 的任务标 `evidence_policy=calibration_only` 与 `concept_status=provisional`，不产生 KC 依赖图或学情自动补强。`structure` 保留确认时的 `goal_analysis/skill_gaps` 快照；每任务带服务端生成且不随结构调整变化的 UUID `task_id`、`objective/instructions/completion_criteria/action_type/resource/resource_id/status`、`practice_count`（1–20）和 `difficulty`，附由 time-control 业务时钟计算的 UUID 集合 `schedule{current_day,today_tasks,overdue_tasks,upcoming_tasks}`、`progress{total,done,ratio}` 与只读派生 `kc_dependency{levels,edges,primary_route}`。`kc_dependency` 只包含课程资料计划的当前任务 KC 及真实先修边递归闭包，节点带 `kc_id/kc_name/task_ids/task_statuses/is_current_task/is_prerequisite/is_blocking/blocking_task_ids`，不含 `p_mastery`/`confidence`；`primary_route` 是到「最深的计划任务 KC」的关键路径（确定性：终点取 depth 最大者、回退时每步取支撑链最长的前驱，并列按稳定库序），**只走真实先修边，相邻两点必有边**，无任务 KC 时为空数组；空图返回空 `levels/edges/primary_route`，不写回计划结构。另附 `provisional_concepts`（0034）：计划任务里没有正式 KC 承接的临时概念（`{name,status}`，按计划里首次出现序），只用于说明这份计划打算覆盖什么，**不参与掌握度/证据/依赖图** |
| GET | /api/plans/{id}/tasks/{task_id}/tutor-context | 校验本人计划和任务归属后返回有界 `problem/kb_id/plan_id/task_id`；任务文字不进入 URL，非法或他人任务统一 404 |
| POST | /api/plans/{id}/tasks/{task_id}/toggle | `{status: pending|done|skipped}` 显式更新任务状态；状态内嵌 `structure_json`，不另建列；响应含 `version`，用于拒绝乱序旧快照 |
| POST | /api/plans/{id}/tasks/{task_id}/complete | 资料阅读显式完成；仅接受带持久化资料的 `read/mixed` 任务，保存 `manual_read` 安全完成证据；打开链接不会自动完成 |
| POST | /api/plans/{id}/archive | 放弃唯一 active 计划并置为 archived；completed/archived 计划只读，不可隐式恢复 |
| POST | /api/plans/{id}/adjust | 为同课程、具有真实学习证据的薄弱知识点生成建议，返回 `status=proposed\|none`、`adjustment_id`、`inserted`。明细含日期、用时、依据和可用教材，可指定替换的任选任务。确认前保留当前日程。 |
| POST | /api/plans/{id}/adjustments/{adjustment_id}/confirm | 在计划行锁内确认，返回 `status=applied` 和进度。相同建议重复确认只应用一次。计划版本、日期、学情或材料已变得不适用时返回 `409 PLAN_ADJUSTMENT_STALE`。 |
| GET | /api/plans/{id}/adjustments | 按时间倒序列出 `reason`、`trigger`、`inserted` 和当前状态 `proposed\|applied\|stale`。 |
| POST | /api/tutor | {problem, message, thread_local_id?, plan_id?, task_id?} 苏格拉底辅导单轮；同 thread 多轮推进 hint_level，只有 `summarize` 完成后回写归因任务 |
| POST | /api/tutor/turns/{turn_id} | 浏览器异步提交。请求体须包含 `thread_local_id`。客户端先生成 UUID，断线重试沿用同一个 UUID 和请求体。服务端受理后返回 202，复用 ID 提交不同内容返回 409 |
| GET | /api/tutor/turns/{turn_id} | 读取本人提交的 `pending`、`completed` 或 `failed`。完成时返回本轮结果，历史对话通过原辅导会话接口读取 |
| GET | /api/tutor/entrypoints | 返回今日未完成计划任务的安全 `plan_id/task_id`，以及本人已核验可用错题的安全 `error_id` 列表；无上下文时返回稳定空状态，不返回题干、答案或完整任务文本 |

计划详情和任务 `toggle/complete` 响应共享单调递增的 `version`。任务状态、完成证据、
计划归档、结构调整或概念重新关联实际发生变化时，在计划行锁事务内递增版本；
相同状态重复置位或相同完成证据重放不递增。前端忽略较旧版本的响应，刷新时保留仍在提交的任务状态。

计划确认的 [发布意图](../apps/api/src/eduagents_api/plan_publication.py)由 `0046` 持久化，
与已确认任务状态同事务提交；只有通过领域校验的用户确认才分配新的用户确认代际。
后来确认的计划会取代较早待发布意图，后台保存先后不能反转确认顺序。发布事务保存正式 Plan、
资源及唯一 active 状态，重复请求返回已保存结果。临时保存失败返回 `PLAN_SAVE_FAILED`，
分钟级 Worker 可在当前账号/课程授权下有限恢复，客户端应查询计划与 thread 状态，避免另建重复计划。
`PLAN_CONFIRMATION_SUPERSEDED` 表示被更新确认取代；`PLAN_CONFIRMATION_CONFLICT` 表示同一
意图内容不符；`PLAN_CONFIRMATION_REQUIRED` 要求再次明确确认；`PLAN_DELETED` 阻止已删除
正式计划被旧重放复活。其他业务拒绝为 `PLAN_SAVE_REJECTED`，停止自动补偿。
旧正式 Plan 保持可读/幂等，旧 completed 确认检查点没有可还原的确认顺序，迁移后必须通过
`POST /api/threads/{id}/resume` 的 `{value:{approved:true}}` 重新确认，不能自动发布。

作答前信心的五级概率映射固定为 `0.1/0.3/0.5/0.7/0.9`。高信心答错率只统计概率
`>=0.7` 的样本；Brier 分数和该比率均只描述预测校准，不评价学习能力。跳过预测时不写
`metacognition_predictions`。重复 `question_id` 在一次提交中只处理首项，避免重复 Attempt。
Explain-back 使用 cheap 文本模型和输入/输出审核；模型或 JSON 失败时保留原文并返回
`degraded=true`，额度耗尽仍返回统一 `INSUFFICIENT_CREDITS/BUDGET_EXCEEDED`。`kc_id` 不存在、
非本人或跨租户统一 `404 KC_NOT_FOUND`；不支持的输入返回统一审核/校验错误信封。
`source_attempt_id` 必须属于当前用户；若同时提供 `question_id`，两者不匹配返回
`SOURCE_QUESTION_MISMATCH`。`rubric_version` 当前为 `explain-back-rubric-v1`；结构化
`quality_score` 只在未来显式通过一致性门槛后展示，默认 `quality_shadow=true`，不影响掌握度、FSRS、
推荐或报告。

Quiz 题目通过 schema 后会进入独立 cheap critic，检查蓝图一致性、难度、答案/解析、歧义和
可用素材中的明确事实冲突。只有 major 问题触发整卷返工，最多一次；第二次仍有 major 时以
`critic_review: exhausted` 结束，禁止无限循环。critic 网关或响应解析失败以
`critic_review: degraded` 保留 schema 合格题目，额度异常不降级而继续走统一 402/429。
事实核验会重新检索但不把素材正文或 critic 原始响应写入任务 state/checkpoint；state 只保留
最多 5 条、每条有界的修复指令和返工次数。

Quiz 的 `done` 使用 schema v2，不再用空 `result` 表示失败：

```json
{
  "schema_version": 2,
  "outcome": "generation_failed",
  "result": null,
  "error": {
    "code": "QUIZ_GENERATION_EMPTY",
    "message": "这次没有生成出可用题目，请重试。",
    "stage": "generate",
    "retryable": true,
    "attempts": 3
  }
}
```

`outcome` 仅允许 `succeeded`、`cancelled_by_user`、`generation_failed`、
`validation_failed`。`succeeded` 只在题目校验通过并成功落库后发送；明确拒绝蓝图才是
`cancelled_by_user`；所有生成轮次没有非空题目数组是 `generation_failed`；至少有一题但
schema 重试耗尽是 `validation_failed`。`confirmation_mode` 为 `required` 或 `auto`，默认
`required`；生成失败诊断只记录 provider/model/feature、响应长度、finish reason、JSON
解析/顶层 key/题目计数、截断、重试轮次及 request/thread ID，不记录题干、密码、token 或学生资料。
如果校验成功但事务未能落库，或落库函数返回空结果，服务端只发送 `error` 事件
（`QUIZ_FINALIZE_FAILED` / `QUIZ_FINALIZE_INVALID`），不会发送 `succeeded`。

### 错题本（用户级鉴权 + 限流）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/errors | 错题列表；筛选 `state`(new\|reviewing\|mastered\|archived\|active) / `cause`(五分类) / `kc_id`，分页 `page`/`page_size`；含题干·选项·答案·解析·我的作答·错误次数·下次复习时间 |
| GET | /api/errors/{id}/tutor-context | 仅本人可读的错题 Tutor 上下文，返回有界 `problem/error_item_id/kc_ids`；他人或不存在的 ID 统一 404，题干不放进 URL |
| GET | /api/errors/stats | 仅统计 `verification_status=verified` 的错题：{total, by_cause(五分类补零), by_state, by_kc(top10)}；待核验数量单列 `pending_verification` |
| POST | /api/errors/{id}/archive | 手动归档：state→archived，退出今日复习队列 |
| POST | /api/errors/{id}/cause | {cause} 错因修正（五分类之一，越界 422） |
| GET | /api/reviews/today | 到期复习队列；计划入口使用 URL 中的 `plan_id/task_id` |
| POST | /api/reviews/{id}/answer | `{response, plan_id?, task_id?, review_duration_ms?}`；客户端必须为一次提交生成并在网络重试间复用 `Idempotency-Key`（≤128 字符）；仅真实到期复习作答可幂等完成 `review_errors/mixed` 计划任务 |
| GET | /api/reviews/{id}/pending-submission | 恢复本人最近待评分复习的原始请求和结果，返回 `{submission:{request,result}\|null}` |
| POST | /api/reviews/{id}/submissions/{submission_id}/retry-grading | `{expected_revision}`；评分成功后只写一次 FSRS/学习证据，任务归因资格按原提交时是否到期判断 |

普通 Quiz 和复习响应增加 `submission_id/grading_status/grading_revision/retry_available`。
评分失败时 `correct=null`，不返回参考答案和解析，不计为错误；Quiz 汇总附
`graded_total/pending_count`，正确率分母使用 `graded_total`。原答案持久化保存，页面提供
“重新评分已保存的答案”；最多首次评分加两次重试。请求的 `expected_revision` 落后于当前
版本时返回当前结果，不再次评分；达到上限返回 `409 GRADING_RETRY_LIMIT`。评分成功的终态
只重放结果。相同提交标识且内容/来源不同返回 `QUIZ_IDEMPOTENCY_CONFLICT` 或
`REVIEW_IDEMPOTENCY_CONFLICT`；同时传 body/header 标识时两者必须一致。旧客户端未传标识
时服务器分配新标识，不能识别旧客户端的网络重放。提交记录的去重与恢复窗口为 730 天。
复习重放仍附 `idempotent=true`，不重复返回掌握度变化。

> 错因自动分类：`POST /api/reviews/{id}/answer` 判错时以 cheap 档 json_mode 重标错因并回传 `cause`；
> 网关 stub 模式不发请求、异常一律回落 `knowledge_gap`（入本初值），绝不冒充分类结果。

### 错题导入与原始来源（用户本人 + 租户隔离）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/errors/imports/capabilities | 上传能力、大小上限、图片/文档后缀和视觉模型是否可用 |
| POST | /api/errors/imports/manual | 创建空的手动草稿 → 201；未确认草稿按用户限额（默认 20）计数 |
| POST | /api/errors/imports | multipart `file` 上传图片/PDF/Word/PPT/文本，保存对象存储原件并返回草稿；文件魔数、后缀和大小均校验 |
| POST | /api/errors/imports/{id}/confirm | `{type, stem, options, my_answer, answer, explanation, kc_names, difficulty, kb_id?, cause, answer_verified}`；创建 `ErrorItem`，不创建 `Attempt`；答案未核验为 `pending` |
| PATCH | /api/errors/{error_item_id}/content | 修改导入错题内容；只能 `pending → verified`，不能倒退；复习/掌握度证据产生后禁止改题型、选项、正确答案、知识点 |
| GET | /api/errors/imports/{id}/source | 本人读取原始来源；图片/PDF `inline`，Word/PPT `attachment`，响应带安全的 `Content-Disposition` 和 `nosniff` |
| GET | /api/errors/{error_item_id}/source | 已保存错题读取来源的等价入口，继续校验错题所有权 |
| DELETE | /api/errors/imports/{id} | 仅可删除未确认草稿；数据库先进入内部 `deleting` 状态，原件删除成功后才删除数据库行 |

`GET /api/errors` 的导入题字段包括 `verification_status`、`source_import_id`、`content_editable`；题目资料错题还返回 `resource_id/resource_question_id`，前端可回到题目资料查看原题。`my_answer` 对导入题来自 `ErrorItem.original_response`，自动练习错题仍来自真实 `Attempt`。`Question.source_type` 为 `generated|manual|image|document`；新导入题的 `quiz_id` 为空并通过 `ResourceQuestion` 归属资料，不会出现在普通测验或教师组卷列表。

`ErrorItem.verification_status` 的状态只能从 `pending` 前进到 `verified`，不能回退；待核验错题不会进入复习、FSRS、掌握度、画像、报告或推荐。题目资料错题的“查看原题资料”链接使用 `/materials?resource_id=<resource_id>&question_id=<resource_question_id>`，页面会通过受保护接口打开资料并定位题目；无效题目参数不会跨资料读取，返回列表时会清理这两个查询参数。
Explain-back 的来源校验错误包括 `SOURCE_ATTEMPT_NOT_FOUND`、`QUESTION_NOT_FOUND` 和
`SOURCE_QUESTION_MISMATCH`。

导入状态为 `draft|confirmed`，对象清理期间内部为 `deleting`；过期草稿由 API 创建请求和 worker 定时任务清理。相关错误码：`ANSWER_NOT_VERIFIED`、`VERIFICATION_ROLLBACK_FORBIDDEN`、`ERROR_ITEM_LOCKED_AFTER_REVIEW`、`ERROR_ITEM_NOT_EDITABLE`、`TOO_MANY_PENDING_ERROR_IMPORTS`、`IMPORT_ALREADY_CONFIRMED`、`IMPORT_DELETE_PENDING`、`ERROR_IMPORT_DELETE_FAILED`、`STORAGE_QUOTA_EXCEEDED`、`SOURCE_NOT_FOUND`。

用户数据导出仍在 `uploads_manifest.json` 保留来源元数据；可用的错题原文件同时写入 `uploads/error_imports/{import_id}/{safe_filename}`，缺失对象以 `available=false` 和 `error=SOURCE_NOT_FOUND` 记录，不阻断其他数据导出。

## 结构化题目资料与真实测评

题目资料不进入普通 KnowledgeBase/RAG。资源文件由 `LearningResource` 保存，题目由
`ResourceQuestion` 保存并通过 `Question.quiz_id = null` 与正式题目脱钩；真实考试/作业
记录使用 `AssessmentAttempt → AssessmentAnswer → ResourceQuestion`。所有端点只返回本人
租户的数据；资源、题目和测评记录的越权访问统一返回 404。

### 题目资料

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/resources` | JSON 创建无文件资料，或 multipart `file` 上传 PDF/Word/PPT/文本/图片；返回 `status=uploaded` |
| GET | `/api/resources` | 本人资源列表 |
| GET | `/api/resources/{id}` | 资源元数据、识别状态和题数 |
| PATCH | `/api/resources/{id}` | 修改标题、科目、年级、学期、资源类型、关联 KB；不自动摄取 RAG |
| DELETE | `/api/resources/{id}` | 删除草稿资源；对象删除失败返回 `503 RESOURCE_DELETE_FAILED`，数据库行保留待重试 |
| GET | `/api/resources/{id}/source` | 本人原始文件；图片/PDF inline，Word/PPT attachment，固定 `nosniff` 和安全文件名 |
| POST | `/api/resources/{id}/extract` | 入队异步识别，状态 `uploaded/failed → extracting → reviewing/failed`；`extracting/reviewing/ready` 重试幂等且不重复入队；`textbook/lecture/notes` 或 `retrieval_policy=reference` 返回 `409 REFERENCE_RESOURCE_NOT_EXTRACTABLE` |
| GET | `/api/resources/{id}/questions` | 题目校对列表；存在未提交 attempt 时不返回参考答案 |
| POST | `/api/resources/{id}/questions/manual` | 手动新增一题，初始 `verification_status=pending` |
| POST | `/api/resources/{id}/confirm` | 按 `resource_question_ids` 选择性确认并将选中错题加入错题本；不创建 Attempt/Quiz |
| PATCH | `/api/resource-questions/{id}` | 修改题干、题型、选项、答案、知识点、页码、区域和置信度 |
| POST | `/api/resource-questions/{id}/verify` | 幂等确认 `pending → verified`；不允许倒退 |
| DELETE | `/api/resource-questions/{id}` | 删除尚未关联错题/测评的误识别题 |

`LearningResource.resource_type` 为 `exam_paper | mock_paper | workbook | worksheet | homework |
`other | single_question`；历史 `textbook | lecture | notes` 仅作为参考资料保留，不出现在新建
题目资料选项中。`LearningResource` 返回 `owner_id/created_by/source_filename/mime_type/size_bytes/sha256/`
`page_count/status/retrieval_policy/linked_kb_id/source_url/question_count/`
`pending_question_count`；`retrieval_policy=questions_only|none` 的题目资料不会自动创建
`Document/Chunk` 或进入普通 RAG。`ResourceQuestion.verification_status` 为
`pending | verified | rejected`；题目识别字段包含
`question_no/page_no/type/stem/options/detected_student_answer/`
`detected_reference_answer/explanation/points/kc_names/difficulty/confidence`，并返回
`is_error_selected` 和 `content_editable`。`is_error_selected` 只有在客户端明确选择题目
加入错题本时才持久化为 true；完成题目校对本身不会默认选择全部题目。`content_editable`
在题目尚未产生 FSRS 复习或掌握度证据时为 true；产生证据后为 false，服务端同时拒绝会
改变判分语义的编辑。`pending` 题不会进入复习、FSRS、掌握度、画像、报告或推荐；confirm
请求中的空 `resource_question_ids/error_question_ids` 表示不选择任何错题。

题目资料返回的 `owner_type` 取值为 `personal | organization`；这是资料契约，不能与知识库返回的 `owner_type=user | org` 混用。

修改 `linked_kb_id` 会在同一事务中按题目保存的 `kc_names` 重新解析每道题的 `kc_ids`；取消关联会清空这些 ID。若资料题已有 `ErrorItem`、`AssessmentAnswer`、`MasteryLog` 或其他学习证据，返回 `409 RESOURCE_KB_LOCKED_AFTER_EVIDENCE`，资料和题目映射均保持原值。

`Question.quiz_id` 对资源题为空；资源题只能在本人租户内读取。题目产生 FSRS review、
ErrorItem mastery evidence 或 AssessmentAnswer mastery evidence 后，改变题型、选项、
正确答案、知识点会返回 `409 ERROR_ITEM_LOCKED_AFTER_REVIEW`；状态只能
`pending → verified`，不能倒退。错误码还包括 `RESOURCE_QUESTION_NOT_VERIFIED`、
`RESOURCE_QUESTION_QUOTA_EXCEEDED`、`RESOURCE_QUESTION_HAS_ERROR_ITEM`、
`RESOURCE_QUESTION_HAS_ASSESSMENT`、`RESOURCE_QUESTION_HAS_ATTEMPT`、`RESOURCE_KB_LOCKED_AFTER_EVIDENCE`、
`QUESTION_HAS_QUIZ_OWNER`、`TOO_MANY_PENDING_RESOURCES`、`RESOURCE_QUOTA_EXCEEDED`、
`RESOURCE_PAGE_LIMIT_EXCEEDED`、`RESOURCE_FILE_TOO_LARGE`、`STORAGE_QUOTA_EXCEEDED`、
`RESOURCE_SOURCE_REQUIRED`、`SOURCE_SAVE_FAILED`、`RESOURCE_DELETE_FAILED`、
`RESOURCE_HAS_ERROR_ITEMS`、`RESOURCE_HAS_ASSESSMENTS`、`RESOURCE_HAS_ATTEMPTS`、
`EXTRACTION_QUEUE_FAILED`。

### 真实作答与错题记录

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/assessment-attempts` | 创建 `draft` attempt；同一资源允许多次 |
| GET | `/api/assessment-attempts` | 本人 attempt 列表 |
| GET | `/api/assessment-attempts/{id}` | 作答和评分；提交前不泄漏参考答案 |
| PATCH | `/api/assessment-attempts/{id}` | 仅 draft 可修改元数据 |
| DELETE | `/api/assessment-attempts/{id}` | 仅删除本人 `draft`；答案级联删除；`submitted/graded` 返回 `409 ASSESSMENT_NOT_DRAFT`，越权或重复删除返回 404 |
| PUT | `/api/assessment-attempts/{id}/answers` | 整体替换当前 attempt 的答案集合；请求未出现的旧答案会删除，空字符串且 `unanswered=false` 也会删除，`unanswered=true` 保存为“未作答” |
| PATCH | `/api/assessment-attempts/{id}/answers` | 部分更新请求涉及的题目；未出现的旧答案保留，明确空答案只删除对应题目 |
| POST | `/api/assessment-attempts/{id}/submit` | `draft → submitted`；至少有一条实际作答或显式 `unanswered=true`，否则 `409 ASSESSMENT_ANSWER_REQUIRED` |
| POST | `/api/assessment-attempts/{id}/grade-or-verify` | 写入评分；`verify=true` 才写 mastery/error；错误通过 `AssessmentAnswer → ErrorItem` 幂等关联，不创建 Attempt |

关联资源时 attempt 类型由 `resource_type` 自动映射：`exam_paper → formal_exam`、
`mock_paper → mock_exam`、`homework → homework`、`workbook/worksheet/other → practice`；
无资源记录才使用请求中的 `practice/imported_record`。attempt 类型为
`formal_exam | mock_exam | homework | practice | imported_record`，状态
只能从 `draft → submitted → graded` 单调前进；作答评分状态为 `pending | graded | verified`。
`draft` 才能保存作答，空字符串不会创建 `AssessmentAnswer`；显式未作答用
`unanswered=true` 持久化为响应文本 `未作答`。`submitted` 后 response 锁定；`verify=false` 只能写入 graded，不能
单独把 answer 标成 verified；`verify=true` 必须为所有已保存答案提供正确性，才会将整次
attempt 置为 graded。相同请求重试幂等，已 graded 的语义字段改变返回 409。
未核验作答/主观评分不进入掌握度、FSRS、画像、报告、推荐。已核验测评答案会纳入
报告真实作答次数和正确率。缺省主观题满分使用 `ResourceQuestion.points`，否则为 `1.0`；
正确得满分，错误得 `0`。主观题的 `score` 只是原始分数，不能自动推断正确性；最终
`verify=true` 必须显式提供 `is_correct`。分数必须满足 `score >= 0`、`max_score > 0`
且 `score <= max_score`，否则返回 `422 INVALID_ASSESSMENT_SCORE`。相关错误码：`ASSESSMENT_NOT_EDITABLE`、
`ASSESSMENT_NOT_SUBMITTED`、`ASSESSMENT_ALREADY_GRADED`、`ASSESSMENT_ANSWER_LOCKED`、
`ASSESSMENT_NOT_DRAFT`、`ASSESSMENT_ANSWER_REQUIRED`、`ASSESSMENT_ANSWER_NOT_FOUND`、
`ATTEMPT_VERIFICATION_REQUIRED`、`ANSWER_CORRECTNESS_REQUIRED`、`INVALID_ASSESSMENT_SCORE`、`INVALID_ATTEMPT_TYPE`、
`INVALID_GRADING_STATUS`、`DUPLICATE_ANSWER`、`RESOURCE_QUESTION_NOT_FOUND`、
`RESOURCE_QUESTION_NOT_VERIFIED`。

### 迁移与导出

0012 新增 `learning_resources`、`resource_questions`、`assessment_attempts` 和
`assessment_answers`，并为 `questions.quiz_id` 改为可空、`error_items` 增加
`original_response/resource_question_id/assessment_answer_id` 引用。迁移会把旧
`ErrorImport` 和 `blueprint.kind=error_import` 的题转成资源，保留 ErrorItem、FSRS、
MasteryLog 和原始对象后再清理隐藏 Quiz；不会删除历史 Attempt。资源 owner、创建者、
测评学生/阅卷人和关联 KB 均有明确 FK 删除语义；downgrade 先移除引用再删除结构化表，
不伪造已删除的隐藏 Quiz。
后续迁移 0024 增加 ErrorItem 的 Attempt/信心快照，0025 增加用户级 FSRS-6 shadow 参数产物，
0027 增加 Explain-back 的来源、rubric 和 shadow 质量分字段；这些 schema 变化不代表已经完成真实
环境验收或启用个体参数/数值评分。

账号导出的 `uploads_manifest.json` 保留原始对象元数据，同时把可读取的资源文件写入
`uploads/resources/{resource_id}/{safe_filename}`，旧错题导入文件写入
`uploads/error_imports/{import_id}/{safe_filename}`。缺失对象记录
`available=false,error=SOURCE_NOT_FOUND`，不阻断其他数据导出。

### 分级辅导附件与题目草稿

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tutor/drafts/capabilities` | 格式、文件/PDF/单次识别页限制及平台视觉计费提示 |
| POST | `/api/tutor/drafts` | multipart 上传 PNG/JPG/JPEG/WebP/PDF/DOCX/PPTX；PDF 先返回真实页数，不自动识别 |
| POST | `/api/tutor/drafts/manual` | 创建手工题目草稿，不产生学习证据 |
| GET/PATCH | `/api/tutor/drafts/{id}` | 查询状态、多题列表，选择并编辑题干、选项、已知条件、当前思路 |
| POST | `/api/tutor/drafts/{id}/recognize` | 按 PDF 页码幂等入队；运行中重复请求不重复入队 |
| POST | `/api/tutor/drafts/{id}/confirm` | 保存不可变题目快照并分配新的 `thread_local_id` |
| GET | `/api/tutor/drafts/{id}/source` | 鉴权预览/下载原件；非本人和跨租户均返回 404 |
| DELETE | `/api/tutor/drafts/{id}` | 删除未确认草稿并事务写对象清理 outbox；已确认返回 `TUTOR_DRAFT_LOCKED` |

状态为 `uploaded -> recognizing -> review -> confirmed`，任何解析/模型错误进入 `failed`，
但原件、选页和手工草稿均保留。`POST /api/tutor` 带 `tutor_draft_id` 时忽略客户端
`problem`，只使用服务端确认快照，并校验快照绑定的 thread。未确认草稿和单纯确认操作不会
写 `Attempt/ErrorItem/MasteryLog/LearnerInsight/Report`；只有原有 tutor 工作流完成
`tutor_summary` 后只将误解原文写入可删除的 `learner_insights`，不写
`MasteryRecord/MasteryLog`。辅导任务完成也不是掌握度证据。

辅导 PDF 只处理用户选择页，并综合文字质量、正文覆盖、图片面积/数量和图形对象判断页面；
完整文本页直接提取，扫描或 mixed 选择页渲染 PNG 并逐页调用视觉模型，真实页码由服务端保留。
默认选择 3 页，单次最多 8 页，总页数 50，144 DPI，单图 4MB，
并发 2，单页视觉 45 秒，整项 120 秒，最多重试 3 次。Word/PPT 沿用本地解析器；检测到
嵌入图片时返回 `EMBEDDED_IMAGES_NOT_RECOGNIZED`，不得臆造图片内容。

worker job 只携带 `tenant_id/draft_id`；图像 Base64 只在一次平台视觉请求的进程内存中构造，
不进入 Redis、checkpoint、日志或 trace。任务业务状态只保存草稿/资源 ID、确认文本和必要页码。
视觉请求固定 `credential_policy=platform`，不会把用户 DeepSeek Key 发送给视觉模型；文本辅导
仍按 BYOK 配置调用用户 DeepSeek。视觉识别可能消耗平台额度，前端在识别前明确展示此边界。

共享网关拒绝任何未显式声明 `credential_policy=platform` 的 `image_url`/视觉模型请求。
视觉/OCR 请求完全不读写共享 cassette；解析到用户 BYOK 的文本请求在 record/live fallback/
replay 各路径也不读写共享 cassette，即使用户允许失败后回退平台。cassette key 不包含 Key、
Key 哈希、密文或 nonce。


DSH 接入保持出题/计划的 `interrupt` 与 `/api/threads/{thread_id}/resume` 契约。
完成后的重复确认返回相同持久化结果，不再重复调用模型、生成题目或重建计划。

计划通过确认后，任务状态与计划入库状态分别记录。读取任务状态时，
`plan_delivery.status=pending` 表示检查点已有确认稿，计划行仍待保存。
`plan_delivery.status=saved` 同时返回 `plan_id` 和 `kb_id`，页面可直接打开已保存的计划。
暂时入库失败时 SSE 返回 `PLAN_SAVE_FAILED`，使用同一线程的 `resume` 保存原确认稿。
课程范围失效时返回 `PLAN_SAVE_REJECTED`，页面提示重新选择范围。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/threads/{thread_id}/agents | 本人根任务的状态、委派 Agent、实际事件、团队预算、审查、失败类型、待确认载荷和已确认计划的保存状态；不存在、他人或内部子角色返回 404 |
| POST | /api/threads/{thread_id}/cancel | 停止本人运行中的根任务并取消子任务，保留已完成交付物；已完成任务保持 completed |
| POST | /api/threads/{thread_id}/retry | 仅 failed/cancelled 可重试，否则 409 TASK_NOT_FAILED；复用已准入输入、身份、范围、版本和已完成成果，忽略替换输入的请求体，返回 SSE |
| GET | /api/plans/{id}/agents | 检查计划所有权后返回原规划任务活动及后续关联的 quiz/tutor；历史会话已清理时可返回 404 |

SSE 首先发送 `task_started {thread_id,status}`，使界面在中断前即可保留权威线程标识。
协作事件是 `trace_event`，其 `type=agent` 且含角色、父子任务标识、事件、摘要；
团队模式的计划 interrupt 另含 `review` 的六项检查和修改建议。团队模式下编辑后需要重新独立审查。
默认 guided 模式返回实际草案与所用资源，确认时校验编辑后的步骤、时长和引用，校验失败返回 `PLAN_EDIT_INVALID`。内部子任务不能通过公共 resume/retry 接口直接改变状态。
前端保留已准入线程的表单与草案最多七天，刷新后查询服务端活动恢复；未准入表单保留半小时。
AI 运行错误支持 `HARNESS_TIMEOUT`、`HARNESS_STEP_LIMIT`、`HARNESS_PHASE_LIMIT`、
`HARNESS_TOOL_DENIED`、`HARNESS_PROTOCOL_ERROR`、`HARNESS_NOT_PAUSED` 和
`HARNESS_CONFIRMATION_REQUIRED`，均有中文提示；预算/BYOK 的既有错误码继续保留。
连接断开与用户主动取消分开处理。GET `/api/threads/{thread_id}/agents`、resume 和 retry
会检查 PostgreSQL 任务锁；无执行者的 `running` 原子收敛为 `failed/HARNESS_INTERRUPTED`，
同时撤销旧执行者的写入令牌。仍有待确认草案时可以继续 resume；已经确认而执行中断时，
使用原线程 retry。completed 的 resume 重放相同业务结果，cancel 保持用户主动取消语义。
出题页面离页会终止其 SSE；重新打开后读取权威任务状态，不把已确认任务误当成未确认草案。

课程出题蓝图在生成题目前核对服务器读取的可用知识点目录，以及本次更窄的 `kc_names`。
模型提交不匹配名称时返回 `accepted=false/QUIZ_BLUEPRINT_KC_INVALID`，让原生循环重新选择；
用户编辑的确认稿不匹配时保留原待确认草案，返回同一错误码。最终落库仍再次核验知识点。
文档为空的历史兼容课程不因该目录校验改变原有行为。

Tutor 的 GET 历史和复盘用于展示。关闭个性化或依赖记忆失效时，历史转入只读展示字段，
新的原生模型会话不读取这些字段。此前版本已经清除的历史不能由此自动恢复；
关闭个性化也不等于删除用户可见的辅导历史。

平台供应商返回余额不足时使用 `MODEL_BALANCE_INSUFFICIENT`，与应用钱包和请求格式错误区分；
充值后才能继续真实模型请求，不能用开发桩替代成功结果。
历史 `GRAPHS_UNAVAILABLE` 错误码为 API 兼容继续保留，表示 AI 运行服务不可用。

教育任务内部由原生 DSH 会话驱动，SSE 继续使用 `node_update/trace_event/token/interrupt/done`
兼容事件信封。完成事件可附 `selected_citations`，按已接受回答的来源顺序替换候选引用。
`node_update.node` 可以是领域工具名（如 `search_knowledge_base`、
`submit_quiz`），不再表示固定图节点；前端显示对应中文动作。蓝图和计划的用户确认
仍由现有恢复接口提交，模型工具不能代替用户批准。


### 作答评分恢复（S4）

Quiz/Review 用 Idempotency-Key 关联一次真实作答；无 key 仍视为新的练习，客户端重试须保留原 key。重复或不属于该 Quiz 的 question_id 返回422 INVALID_QUESTION_SET，整个请求不写部分证据。允许部分提交，total为已提交题数；unanswered_question_ids明确列出缺题，未全答/未全评分不自动完成计划任务。

主观题先持久化原答案与pending Attempt，事务外调用评分，结果保存后按认领token/评分revision/题目快照及当前权限写正式证据。模型失败、未知分数与取消保持pending，不更新BKT/错题/FSRS；最多3次评分尝试。已缓存的有效评分在证据事务失败后可通过原key或retry-grading继续提交，不重复调用模型。旧进程在认领被替换后不能覆盖新结果。

GET /api/quiz/{quiz_id}/submissions/{submission_id} 与 GET /api/reviews/{error_item_id}/submissions/{submission_id} 返回本人该来源的评分状态；没有模型调用或业务写入。grading_in_progress表明认领处理中，前端可查看进度；grading_error表示题目/复习状态变化，需要核对原作答，retry_available=false。重复请求在PG事务外等待至现有gateway_request_timeout_seconds预算，超时保留pending状态；评分认领15分钟租约用于崩溃恢复，不限制模型上下文或输出。

评分、错因分类和申诉使用System规则与结构化User数据分离。真实资源测评的用户核验维持原契约，不称教师权威评分。申诉只接受live模式的合法0–1分数；未知/非法输出返回202待人工复核。一次跨及格线纠正重放BKT有效观察并更新LearningEvent投影，未复习的原错题归档，已有FSRS复习与确认Plan保留。重复相同纠正不增加证据；再次相反纠正返回409需人工复核。历史观察无法确认顺序/判定时返回409，不猜测、不覆盖当前掌握度。


## 课程项目工作区

课程作为学习项目管理，沿用知识库/文档权限与现有资料、指南、知识图和计划功能。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PATCH | /api/kb/{kb_id} | 编辑名称与学科；仅个人所有者或机构管理员可写。元数据修改保持 kb_version、教材版本和向量不变 |
| GET | /api/chat/sessions/{session_id} | 读取本人会话元数据，用于从课程页打开不在全局最近列表中的旧会话；他人统一 404 |
| PATCH | /api/chat/sessions/{session_id}/course | `{kb_id: UUID或null}`，设置或移除本人会话的课程归类；目标课程必须当前可读 |
| GET | /api/chat/sessions?course_id=UUID&limit=51 | 按当前授权课程读取会话；支持成对的 before（updated_at）和 before_id 游标，limit 为 1–200 |

明确归类优先于历史检索课程推断。归类不修改原消息、引用、当前检索来源、Tutor 收据或 Harness 归档；
移除归类后不会被旧消息里的课程 ID 自动拉回。课程删除后，显式归类解除而对话保留。
当前检索来源仍由对话顶部选择，课程内新对话默认选择该课程。

课程创建、编辑、删除后的导航与课程名称同步更新。课程置顶属于当前浏览器中按用户隔离的偏好，
不宣称跨设备同步。会话归类持久化到 PostgreSQL，跨设备读取一致。已有未归类会话继续沿用历史来源推断。
