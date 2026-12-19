# 原生 Harness 在线验证与 cpu1 部署

公网地址现为 **https://suwen.adfgt.xyz**。最新公网体验、PDF 和公式通用修复见本文末尾的
“公网与教材公式验证”节；下文 `054859c78f0e` 的部署及测试保留为上一轮真实记录。

本轮已将 `course-learning` 源码 `054859c78f0e5f426a72e99b563cecee95439717` 部署到 cpu1。
该提交包含此前 `c437cedc` 的补修及本轮新增的在线调用计时。API、Worker、Web 使用新镜像，
真实 DeepSeek Flash、标准 MCP、原生 Skill、原生会话恢复和授权教材引用均已实测。
本文更新此前报告中“在线模型未验证成功 / 尚未部署”的状态，历史失败记录仍保留。

此前一次 `HARNESS_TIMEOUT` 缺少逐调用日志，本轮没有复现，不能据此断言历史根因已经查明。
没有增大 180 秒 Harness 超时，也没有改变模型、工具权限、计费或执行架构。

## 源码修改与实际调用链

新增 [scripts/native_live_gateway.py](../../scripts/native_live_gateway.py) 的 `ObservedGateway`。
它包装现有 ModelGateway，只记录 request_id、调用序号、Schema 数量/摘要、输入 token 估计、
首项时间、完整调用时间、工具名、用量、费用及安全错误元数据；不记录提示词、回答、工具参数或密钥。
流关闭失败保留原始供应商异常，取消仍向上传播。这个包装只用于显式开启的集成测试和临时验证 API，
正式 API 使用原有 OpenAIGateway，没有常驻诊断包装或第二套 Runtime。

[在线集成测试](../../tests/integration/test_native_mcp_memory.py) 使用真实 SDK 和在线模型，
保留原网关的预算、用量落库及供应商重试。新增
[单元回归](../../tests/unit/test_native_live_gateway.py) 验证请求/结果透传、内容不进入日志及关闭异常不覆盖原始异常。

真实链路为：

```text
当前用户 token / PG 身份核验 → /api/chat
→ HarnessRuntime / AgentTask / Memory 代际与权限检查
→ RuntimeManager → HarnessGateway / Bridge → 官方原生 SDK Session / Agent Loop
→ 原生 skill 或官方 MCP Client → EducationTools 原 handler → PG / Milvus
→ 原生 Model Adapter → 现有 OpenAIGateway → 在线 deepseek-flash
→ 每次物理调用 UsageLog → 来源/支持性核验 → Checkpoint / 回答落库 → SSE
```

关键入口：`apps/api/src/eduagents_api/harness_runtime.py:HarnessRuntime.stream_chat`、
`packages/core/src/eduagents_core/harness/runtime_manager.py:RuntimeManager.lease`、
`harness/gateway.py:HarnessGateway`、`education/mcp.py:capabilities`、
`education/qa.py:QuestionAnswerTools.submit`、`apps/api/src/eduagents_api/routers/chat_stream.py:_event_stream`。
完整结构沿用 [architecture.md](architecture.md) 中的原生 MCP / Skill / Memory 设计。

## 实际测试结果

本机测试使用临时 PostgreSQL 18、测试夹具独立 Redis、真实 SDK `0.2.2rc2` 和现有在线平台凭据。
线上测试使用 cpu1 的现有唯一用户、现有 3 个课程知识库和原有教材；没有创建新账号、重置密码或发布新计划。

| 测试 | 结果 |
| --- | --- |
| `python -m pytest tests/unit/test_native_live_gateway.py -q` | 3 passed |
| `python -m ruff check scripts/native_live_gateway.py scripts/check_docs.py tests/unit/test_native_live_gateway.py tests/integration/test_native_mcp_memory.py` | 通过 |
| `python scripts/check_docs.py` / `git diff --check` | 13 份维护文档通过；差异检查通过 |
| 显式开启 `test_live_native_model_selects_skill_and_mcp_on_real_test_domain_data` | 1 passed / 4 deselected，48.11 秒；真实在线模型、原生 Skill/MCP |
| cpu1 ARM64 `docker compose ... build api web` | 退出 0，140.52 秒 |
| 标准 MCP Client initialize / list_tools / list_courses | 验证端口及正式端口均通过；14 个公开工具，伪造其他 user_id 被拒绝 |
| 新镜像验证 API 的 Skill/MCP 聊天及同会话追问 | 均完成；保留相同 Native Session ID、代际 1 和非空归档 |
| 新镜像验证 API 教材 `oneOf` 问答 | 完成，2 条引用保存 |
| 正式 API 跨进程恢复验证 API 创建的会话 | 完成；相同 Native Session ID、代际 1 和非空归档 |
| 正式 API 教材 `oneOf` 问答 | 完成，3 条引用保存；每条原文通过 Web 同源代理打开均为 200 |
| Web 同源未授权知识库请求 | 403，模型调用前拒绝 |
| `/api/health/ready`、Web 首页、Web `/api/config/public` | 全部 200；PG / Redis / Milvus / Worker / vector_audit 为 ok |

本机在线测试的实际命令如下；凭据来自已有配置，命令中的数据库只属于临时测试环境：

```bash
export LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib
PY=/home/shunw/miniforge3/envs/eduagents/bin/python
EDUAGENTS_LIVE_NATIVE_SMOKE=1 INTEGRATION=1 APP_ENV=dev \
  REGISTRATION_MODE=open PUBLIC_REGISTRATION=true \
  DATABASE_URL=postgresql+asyncpg://edu_app:edu@127.0.0.1:44801/live_test \
  MIGRATION_DATABASE_URL=postgresql+asyncpg://postgres:live-test-only@127.0.0.1:44801/live_test \
  "$PY" -m pytest tests/integration/test_native_mcp_memory.py \
  -k live_native -q -s --disable-warnings --maxfail=1 --tb=short
```

四次模型调用分别为 2772 / 2109 / 2243 / 23465 ms。前三次读取 Skill、课程、错题、
画像、薄弱知识点、计划和 Memory，第四次生成回答；输出 962 字符，模型报告成本合计 0.02837 元。
本次没有出现工具循环、工具 Schema 错误或 180 秒超时。普通聊天的模型实际可见 14 个工具：
12 个 MCP 工具、Host Memory 工具和 `skill`，不能把它描述为“14 个 MCP 工具”。
公开 MCP 的 14 个工具还包含课程检索/原文读取；课程 QA 此次可见 20 个工具。

以下为真实服务器 HTTP 请求结果，不是 P50/P95 或同条件性能对比：

| 阶段与案例 | request_id | 首 token / 完成 ms | 物理模型调用 | UsageLog 成本元 | 结果 |
| --- | --- | ---: | ---: | ---: | --- |
| 旧服务连通基线 | `7afdf489bca149c0bcd42ef0339110df` | 2884 / 3015 | 1 | 0.002008 | 完成 |
| 验证 API：三天、每天 30 分钟建议 | `6a02ff4b611d4144b33e8bea1a894d53` | 3405 / 15729 | 3 | 0.059854 | 原生 Skill + 多个 MCP；完成，未发布计划 |
| 验证 API：同会话追问 | `0166eba703e843d2a33f5564570815ad` | 1023 / 1270 | 1 | 0.033960 | 原生会话保持 |
| 验证 API：MCP Client/Server 职责 | `6646c21a578e46319eba4252f3529676` | 17392 / 18825 | 10 | 0.424162 | 资料不足拒答，0 引用；正向引用断言失败 |
| 验证 API：教材 oneOf 规则 | `b21d4d71217846ceb87bab32c115caa8` | 9262 / 10118 | 6 | 0.064598 | 完成，2 引用 |
| 正式 API：跨进程同会话追问 | `7d4ce5d15de643fdac78ff12c7384155` | 3348 / 3605 | 1 | 0.034190 | 同 Native Session 原生恢复 |
| 正式 API：教材 oneOf 规则 | `a804d82ff18e4f349d149a67242b6608` | 11280 / 12019 | 7 | 0.101688 | 完成，3 引用 |

六次新版本 HTTP 案例共 28 次实际模型调用，UsageLog 均为 `actual`，成本合计 0.718452 元；
其中包括资料不足案例的费用。普通聊天 `done.usage.cost_cny` 是最终模型结果费用，
多轮总费用以全部物理 UsageLog 为准；课程 QA 的 `done.usage` 当前为空，不能把它解释为零调用/零成本。
这些是应用按供应商用量计算的成本，未核对供应商账单。服务器保留已有
`LOCAL_UNLIMITED_USAGE=true` 配置，不将这次供应商成本描述为钱包实际扣费。

服务器环境为 ARM64 Neoverse-N1、4 vCPU、23974 MiB 可见内存。每个案例串行执行，
没有并发压测、固定多样本预热或冷/热性能基准；验证端口第一次聊天包含 Runtime 启动，
追问复用 Runtime，正式 API 首次追问从 PG 归档恢复。不能据此声称延迟或检索质量提升。

## 真实失败及边界

初次课程正向 smoke 问的是 MCP Client/Server 职责，但当前 AI Agent 课程只有
《06 Harness 工具机制》的两条父/子块在 JSON Schema 描述中提到 MCP，没有职责原文。
检索完成、有界重查、读取原文后，最终状态为 `refused=true`、
`refusal_reason=insufficient_evidence`；“必须有引用”的测试断言实际失败。
没有放松来源核验，也没有把这个结果改写为正向通过。

随后独立测试教材实际记载的 oneOf：至少两个分支，且一个值恰好匹配其中一个。
验证 API 得到 2 条引用，正式 API 得到 3 条引用；保存及原文打开均成功。
这证明当前正向引用链路可用，不证明所有章节题都能检索到答案或引用数量最优。

部署期间 SSH 曾在密钥交换/连接复用时中断。改用现有密钥、严格已知主机核验及客户端
`diffie-hellman-group14-sha256` / `aes128-gcm@openssh.com` 后完成操作；
只调整本次运维客户端，没有修改服务器 SSH 配置或应用超时。它不是历史模型超时的已证实根因。
初次 Web 代理探针误用了不存在的 `/api/public-config`；改为项目真实 `/api/config/public` 后 200，
没有因此修改路由或产品代码。

## 部署、数据及回滚

实际镜像：

- API / Worker：`suwen-ai-backend:054859c78f0e`，image ID
  `sha256:de02e011a67b7a86a3f28085086274654448869260b97935cd2619f7ce45e873`。
- Web：`suwen-ai-web:054859c78f0e`，image ID
  `sha256:d74dfa95413247b8385a7201587b31edc623f41897963dd1237671d1089848de`。
- current：`/home/ubuntu/suwen-ai-app/releases/native-054859c78f0e/suwen-course-learning`。
- SDK / runtime-bin：均 `0.2.2rc2`，真实 `linux-arm64` 二进制；MCP `1.30.0`，pymilvus `3.0.4`。
- 保留原运行环境 `APP_ENV=dev`、在线 deepseek-flash，开启
  `HARNESS_NATIVE_EXTENSIONS_ENABLED=true` 和 `EDUCATION_PROMPT_VERSION=edu-v3`。
  这次是现有演示环境实机验证，不是新增生产安全配置验收。

服务器 current 原来是解压源码目录而非 Git checkout，因此使用版本化发布目录。
构建期间旧服务保持运行；独立端口 18001 验证通过后，才替换 API / Worker / Web 并原子切换 current。
共享对象目录仍为 `/home/ubuntu/suwen-ai-app/objects`。没有执行 Alembic、Milvus 迁移、重编码、
历史用户清理或 Archive 备份；DB head 保持 0052，Embedding、MinerU 与 Milvus 服务保留。
API / Worker / Web 的 CpuQuota、NanoCpus、Memory 均为 0、Cpuset 为空，没有增加资源硬限额。

切换前和正式 smoke 后均核对：12 组保留业务表哈希一致，23 条原有 Harness
archive/state/pending 哈希一致。仍为 1 用户、3 KB、34 文档、5717 Chunk、1 Plan、
1 Memory、3 Attempt、4 ErrorItem、2 TutorTurnReceipt。仅增加本轮聊天、UsageLog 和
4 条 smoke Harness 会话，不能把这些授权体验记录误称为零业务写入。

实际运维脚本与不含原文/密钥的回执位于本机
`/home/shunw/.local/share/eduagents-migration/native-live-deploy/`；
服务器发布父目录保存 build、canary validation、production-test 和 deployment 回执。
本次实际执行的主要命令：

```bash
# cpu1 发布目录内：构建与正式切换
SUWEN_RELEASE=/home/ubuntu/suwen-ai-app/releases/native-054859c78f0e/suwen-course-learning
docker compose -p suwen-ai-app -f "$SUWEN_RELEASE/compose.app.yml" \
  -f "$SUWEN_RELEASE/compose.release.json" build api web
docker compose -p suwen-ai-app -f "$SUWEN_RELEASE/compose.app.yml" \
  -f "$SUWEN_RELEASE/compose.release.json" up -d --no-build api worker web
```

在线验证实际由本机 `remote.py` 调用 `run_canary.py` / `retest_qa.py` /
`start_production_smoke.py`，在相应容器中执行 `http_smoke.py`。
该脚本只为已授权的唯一用户生成正常 access token，不打印 token、不重设密码。
验证 API、临时启动器和正式容器临时测试脚本已经清理；本机专用临时 PG 容器也已移除。
保留的是元数据日志与回执，不是包含旧 Memory 原文的归档备份。

可执行的应用回滚（先停止接收新任务、等待已确认业务提交完成）：

```bash
SUWEN_PREVIOUS=/home/ubuntu/suwen-ai-app/releases/repair-20261215/suwen-course-learning
SUWEN_RECEIPT=/home/ubuntu/suwen-ai-app/releases/native-054859c78f0e
docker compose -p suwen-ai-app -f "$SUWEN_PREVIOUS/compose.app.yml" \
  -f "$SUWEN_RECEIPT/compose.rollback.json" up -d --no-build api worker web
curl --fail http://127.0.0.1:18000/api/health/ready
python3 - <<'PY'
from pathlib import Path
root = Path('/home/ubuntu/suwen-ai-app')
link = root / 'current.rollback.next'
link.unlink(missing_ok=True)
link.symlink_to(root / 'releases/repair-20261215/suwen-course-learning', target_is_directory=True)
link.replace(root / 'current')
PY
```

rollback override 明确指定原 backend `8d45b6f` 和原 web `mineru-qwen3`；旧镜像和旧配置保留。
无 Schema 变化，回滚不降级/清空数据库或向量集合。本次没有实跑旧镜像读取新增 MCP/Skill 归档的
回退演练，因此不保证这些新会话在旧功能集下完全恢复；必要时用 SDK 公开接口受控创建新 Session，
保留合法业务 state/pending，不编辑不透明 Archive。

尚未覆盖：历史 180 秒故障的逐调用根因、长时间在线稳定性/并发 P50-P95、完整教材相关性评测、
正式计划发布与所有业务的真实模型复测、真实浏览器交互及流式撤销期间已经发送内容的追回。
原有受控 PG / ARQ / SDK / Milvus 回归结果仍见 [test-report.md](test-report.md)。

## 公网与教材公式验证

公网入口为 **https://suwen.adfgt.xyz**，Cloudflare DNS-only A 记录指向 cpu1，宿主 Caddy
负责 HTTPS 和 `/` → `127.0.0.1:13000` 代理，保留原有 `api.adfgt.xyz` 服务。
HTTP 重定向 HTTPS，真实 `/login`、`/api/config/public`、`/api/health/ready` 均返回 200。
运行环境改为 `APP_ENV=prod`、`WEB_ORIGIN=https://suwen.adfgt.xyz`，关闭公开注册、故障注入和
私网网页导入。继续使用唯一学生账号 `agent-demo@eduagents.cn`，没有新建用户或改变角色。
密码按用户明确授权通过标准重置接口修改，随后真实密码登录和 `/me` 均为 200；不在源码或报告中保存密码。

### 通用公式问题与修复链路

实际链路为：原始 PDF/Markdown → PDF 原生文本检查与 MinerU Basic → 按页结构化元素
→ 父子分块 → PostgreSQL / Milvus 原生 BM25 与 Dense → 授权证据与原文引用
→ `ModelMarkdown` / `MathText` → 引用卡片及完整原文抽屉。
没有针对某个公式的替换规则，不改写数学内容或数据库中的原文。

| 已复现原因 | 实际整改 |
| --- | --- |
| 将 `\mathrm{softmax}` 中的英文误判为 prose，丢掉整个公式定界符，之后只渲染局部 | 平衡 TeX 参数扫描与 KaTeX 验证，支持通用命令、嵌套参数、英文变量、中英文 `\text` 和矩阵/推导环境 |
| 1000/2000/4000 字符的识别或纠错限制误伤长公式 | 去掉这几项公式长度阈值，保留整体业务输入预算及 KaTeX 安全边界 |
| 遇到不支持的显式 TeX 后只渲染合法后缀，形成误导性的局部公式 | 保留完整显式公式边界，无法渲染时完整显示源码，不猜测修改公式 |
| 引用 `highlight` 是文本前缀，可能停在 `\sqrt{` 中间；高亮分片又破坏完整公式 | 卡片省略未完整的公式尾段；抽屉对结构化块一次渲染，普通文字仍精确高亮 |
| PDF 字号判断将根号、数学字母、上标等识别为章节标题 | 数学片段不参与原生字体标题判断；通用 TeX 和数学字母触发结构化解析 |
| 4 核 CPU 批量解析超过 240 秒后回退，丢失分式与上下标结构 | 本部署 `MINERU_TIMEOUT_SECONDS=900`、`PDF_DOCUMENT_TIMEOUT_SECONDS=1200`，低于 1800 秒 Worker/入库租约；串行重建两份新 PDF |
| `:eqlabel:`、`:eqref:` 等教材角色语法直接暴露 | 展示为可读的公式标识/引用元数据，保留原始 ID 和受保护的代码示例 |

核心位置：
[katex.tsx](../../apps/web/lib/katex.tsx) 的 `proseOutsideTexArguments`、`normalizeMarkdownMath`、
`tokenizeMathDisplay`、`completeMathExcerpt`；
[citations-panel.tsx](../../apps/web/components/chat/citations-panel.tsx)、
[context-drawer.tsx](../../apps/web/components/chat/context-drawer.tsx) 的 `HighlightedChunk`；
[pdf.py](../../packages/core/src/eduagents_core/document_recognition/pdf.py) 的 `_is_math_fragment`、
`_extract_lightweight_markdown`；
[mineru_client.py](../../packages/core/src/eduagents_core/document_recognition/mineru_client.py) 的
`page_needs_basic_mode`。此外
[enrichment.py](../../apps/worker/src/eduagents_worker/enrichment.py) 修正新文档增强失败时误称“旧版本”的文案，
继续保留语义 KC 覆盖检查。

### 真实 PDF 与验证结果

两份 PDF 上传到原有“深度学习 · 动手学深度学习”知识库，未替换原有 34 份文档：

| 材料 | 来源与范围 | 实际重建结果 |
| --- | --- | --- |
| `Attention Is All You Need（Transformer原论文）.pdf` | [arXiv:1706.03762](https://arxiv.org/pdf/1706.03762)，15 页、2,215,244 字节 | version/published_version=2；9 页 Basic、6 页 lightweight、0 页视觉兜底；168 秒 |
| `动手学深度学习-注意力与评分（官方PDF第640-650页）.pdf` | [D2L 官方中文 PDF](https://zh.d2l.ai/pdf/Dive-into-Deep-Learning-mxnet.pdf)，从完整 2425 页 PDF 提取原物理页 640–650，11 页、1,318,941 字节 | version/published_version=2；11 页 Basic、0 页视觉兜底；365 秒 |

中文 PDF 原来有 8 页发生解析超时并使用原生文本、3 页使用视觉兜底。延长等待并重建后，
11 页均完成 Basic 解析；页级 `PDF_NATIVE_TEXT_INCOMPLETE` 仍是对原始文本层的检查警告，
不表示 Basic 结果再次超时。引用页码是上传文件内部页码，例如第 6 页对应原 PDF 物理页 645，
不是书中印刷页码；文件名保留来源范围。

原 Markdown 的完整 softmax 公式以及保存的答案原本就包含正确 LaTeX。
真实浏览器已打开原文抽屉，确认 softmax、分数、根号、矩阵和维度作为完整数学内容显示。
原生提取的中文章节第 6 页，修复前有 `√`、`𝑑以` 等错误标题，修复后保留真实章节标题与全部 7 个根号字形。
重建后真实在线问答 `1d83cd5ccb8c49f8ace08c4be5505d49` 用时 10682 ms，4 条引用分别指向
原 Markdown、中文 PDF 第 6/10 页和论文第 4 页，全部原文接口返回 200。
这是单样本功能验证；没有计算教材 Hit@K、Recall@K、MRR、nDCG 或 P50/P95。

### 同账号业务体验

以下均通过公网 HTTPS、当前学生身份和现有 DeepSeek Flash；耗时是单请求墙钟时间：

| 场景 | 实际结果 |
| --- | --- |
| 原生 Skill/MCP 聊天、同一原生会话追问 | 9176 / 1843 ms；自主调用课程、错题、弱点、复习、计划工具和 Skill |
| 原 PDF + Markdown 问答 | 16518 ms，5 引用；后续上述重建问答为 10682 ms、4 引用，语料版本及上下文不同，不能当作性能对照 |
| Guided Plan 草案 | 14541 ms；持久化 awaiting_confirmation；3 天分别 25 分钟，遵守本次每天 30 分钟目标，未被原有 45 分钟偏好覆盖 |
| 草案确认边界 | 用户测试取消草案，保留原 active Plan `76150cef-ef54-4fc2-a02b-79f210af8266` 的 11 个任务，没有发布第二份正式计划 |
| 出题蓝图、用户确认生成两题 | 10237 / 7828 ms，成功保存 Quiz |
| 作答、幂等重放 | 340 / 222 ms；体验答案一错一对，返回相同的两个 attempt_id 和同一 submission_id；正式 BKT 与错题记录随实际作答产生 |
| ARQ 辅导及现场恢复 | 入队 202，Worker 完成；GET 原辅导会话 200，恢复用户/助手消息；没有直接提供完整解法 |
| 画像、Memory、复习、资料、推荐、报告、计费等 | 23 项基础检查通过；Memory 保留 1 条；学生访问 admin/teacher 被拒绝 403 |
| 浏览器密码登录、会话恢复、引用原文 | 真实登录、refresh、me、聊天历史与原文接口均通过；公网源码抽屉截图保存在私有运维目录 |

体验作答确实更新正式学习数据，不能称为“无业务写入”或真实学习效果提升。
没有清空历史 Memory、修改原有正式计划、提权、删号或发起支付。
钱包检查为 20.0000 → 14.8770 元，期间包括 PDF 增强及在线体验调用，不能把全部差额归因于一次问答。
仅验证了 Memory 读取/预览，未对原有唯一 Memory 再做删除/纠正试验。

### 实际测试命令

```bash
cd /home/shunw/eduagents/apps/web
npm run test:unit -- lib/__tests__/katex.test.ts lib/__tests__/math-text.test.tsx \
  components/chat/__tests__/model-markdown.test.tsx \
  components/chat/__tests__/context-drawer.test.tsx \
  components/chat/__tests__/citations-panel.test.tsx
npx tsc --noEmit
npx eslint lib/katex.tsx components/chat/citations-panel.tsx \
  components/chat/context-drawer.tsx components/chat/__tests__/citations-panel.test.tsx

cd /home/shunw/eduagents
PY=/home/shunw/miniforge3/envs/eduagents/bin/python
"$PY" -m pytest tests/unit/test_document_recognition.py tests/unit/test_chunking.py -q
"$PY" -m pytest tests/integration/test_pdf_recognition_ingestion.py -q
"$PY" -m ruff check packages/core/src/eduagents_core/document_recognition \
  tests/unit/test_document_recognition.py apps/worker/src/eduagents_worker/enrichment.py
"$PY" scripts/check_docs.py
git diff --check
```

前端 **68 passed**，3.92 秒；PDF/分块 **37 passed**，2.04 秒；TypeScript、相关 ESLint 和 Ruff 通过。
PDF 入库集成命令 **1 skipped**，本机未设置集成环境，不能计为通过；实际 PostgreSQL/Milvus/ARQ
入库、重建、版本发布与来源验证使用服务器真实两份 PDF 完成。
修复前的新增用例复现 2 项前端失败（长定界符和不支持命令）、3 项 PDF 路由失败。
上轮关于 softmax 和引用切片的失败记录也保留，未用 Mock 成功替代公网验证。

### 部署与保留边界

代码提交：`cf6eb73907e9a5e914d7201303452a3bc578557f`、
`51c50839ab26b7b6863ec4017bb96b6d187434fd`、
`3efc6218a2f20024aff5475c0ec30fc681c45d48`、
`0a197b86d98d8beeca9509ac6a994ba0619c3819`、
`0f9cc3cffd751f68570de698b4cfe60f57f8173f`，均已推送 origin/course-learning。
API/Worker 镜像 `suwen-ai-backend:0a197b86d98d`；最后一项只修改 Web，使用
`suwen-ai-web:0f9cc3cffd75`，不因引用卡片补修重启后台入库。
首轮 API+Web 构建 132.98 秒，Web 补修构建 31.58 秒，均 exit_code=0。
发布使用版本化目录、验证端口及保留的旧镜像/配置，不操作原有数据库 Schema，head 保持 0052。
首轮切换前后 12 组业务表和 32 条 Harness archive/state/pending 哈希完全一致；之后仅按用户授权
新增体验数据、重建两份新 PDF。没有给 API/Worker/Web 或 MinerU 增加 CPU/内存硬配额。

回执、脚本和不含认证信息的测试结果位于本机
`/home/shunw/.local/share/eduagents-migration/native-live-deploy/`。
服务器每次发布父目录保存 `release.json`、`web-build-result.json`、`deployment.json`、
`compose.rollback.json`；共享原文件仍在 `/home/ubuntu/suwen-ai-app/objects`。
应用回滚只使用对应旧版本镜像与配置，绝不清空数据库或 Milvus：

```bash
SUWEN_PREVIOUS=/home/ubuntu/suwen-ai-app/releases/native-0a197b86d98d/suwen-course-learning
SUWEN_RECEIPT=/home/ubuntu/suwen-ai-app/releases/native-0f9cc3cffd75
docker compose -p suwen-ai-app -f "$SUWEN_PREVIOUS/compose.app.yml" \
  -f "$SUWEN_RECEIPT/compose.rollback.json" up -d --no-build web
curl --fail http://127.0.0.1:13000/login
```

全应用回滚可使用 `native-0a197b86d98d/compose.rollback.json` 与原
`native-054859c78f0e/suwen-course-learning` 的 compose 文件；先等待已接收任务完成，
再切换服务并原子恢复 current。未对该最后一轮应用回滚再做实跑演练。
两份 PDF 的 v2 已正常发布，此回滚不会恢复旧分块或降级文档版本。

运维失败也如实保留：一次历史构建器字符串替换误伤变量名，启动前 SyntaxError，旧服务不受影响；
SSH 断连或 35 秒传输超时后先读取回执，再执行幂等重试。浏览器直连偶有网络变更/TLS 失败，
经已有 SOCKS 传输完成真实登录和原文交互，不将运输失败计作业务成功。
一个临时浏览器诊断异常曾带出测试 Authorization header，该测试会话已通过标准 logout 撤销，
之后错误日志做首行与 Bearer 脱敏；未将令牌写入 Git。

保留的问题：两份 PDF 的知识增强曾因语义 KC 覆盖不足失败，发布原文仍可检索；没有绕过覆盖门槛。
OCR 可能产生“语法合法、语义错误”的表达式，KaTeX 不能证明数学或 OCR 正确，仍需对照原始 PDF；
不支持的 TeX 展示完整源码。已重建的历史分块 ID 不保证永久可打开，最新来源验证使用 v2 的有效 ID。
没有重新运行全部业务测试、完整教材 qrels 评测、长时间负载或流式撤销测试，也不声称所有任意输入均可恢复。

## 会话分类、公式入口与测试数据收尾

本轮完成原先未上线的会话导航，并按用户提供的 ChatGPT 侧栏样式改为
**新聊天 / 会话类型入口 → 置顶 → 可展开的课程文件夹 → 最近会话**。
普通对话与辅导讲解可以单独查看；课程文件夹直接展示对应会话，支持展开、收起和课程内新建。
未关联课程的会话放在最近列表；置顶会话独立展示，不在课程内重复列出。
多课程会话可出现在其实际涉及的多个课程中，仍使用同一个 Session ID。
搜索会展开匹配的课程；时间分组使用实际日历日期，不再把全部记录写成“最近 7 天”。
长标题不能挤掉辅导标签。没有新增项目、资料空间、插件或另一套 Agent Runtime。

### 源码与修复

当前链路：`GET /api/chat/sessions` → 当前用户会话与消息中的资料范围
→ 辅导任务的课程/正式 Plan 关联 → 当前 PG RLS 和机构权限过滤 → `SessionOut`
→ 前端类型选择与课程文件夹 → 既有 `/chat?session=`、TutorWorkspace 和原生 Harness 恢复。
课程名称、标题不是分类或权限的推测依据；没有直接解析 Native Archive。
累计课程 `courses` 与最近一轮 `current_kb_ids` 分开，前者用于归类，后者用于恢复发送范围。

关键源码：

- [chat_sessions.py](../../apps/api/src/eduagents_api/routers/chat_sessions.py)：
  `course_ids_from_metadata`、`session_courses`、`list_sessions`、`rename_session`。
- [schemas.py](../../apps/api/src/eduagents_api/schemas.py)：`SessionCourseOut`、`SessionOut` 的
  `courses` / `current_kb_ids`；兼容字段缺省为空。
- [session-list.tsx](../../apps/web/components/chat/session-list.tsx)：课程树、类型入口、置顶/最近、
  新聊天、菜单和删除确认；[chat-session-filters.ts](../../apps/web/lib/chat-session-filters.ts)：类型/课程/搜索与日历分组。
- [chat/page.tsx](../../apps/web/app/chat/page.tsx)：恢复最近资料范围、课程内新建；
  [recent-sessions.tsx](../../apps/web/components/nav/recent-sessions.tsx)：最近入口的辅导与课程标签。
- [message-list.tsx](../../apps/web/components/chat/message-list.tsx)：空态推荐问题用共享 `MathText` 渲染，
  点击仍发送原始 `SAMPLE_QUESTIONS` 文本。

截图中 `$e^x$`、`$y=ax^2+bx+c$` 原文本身正确；漏掉的是推荐按钮的展示入口。
此次补上该入口，数学内容不回写或被替换。
真实 PostgreSQL 回归还复现重命名 500：`flush` 后访问服务端计算的 `updated_at` 引发
异步 ORM 隐式 I/O / `MissingGreenlet`。现在在事务中 `await session.refresh(..., ["updated_at"])`，
返回辅导类型和合法课程关联；不改数据库 Schema。

业务代码依次已推送 `ef1b0fa274908823050c16c16dbef675806b1f05`、
`ea353fe6a907abc95ce02c7a1421b99d2cb003fc`、
`e338eb9d6e2bbc14f6beb586bebbd919f704588f`、
`ed0f34595c1a631a0ca6c4c320f03081e3419a26`；最终布局以最后一项为准。

### 测试与实际体验

```bash
cd /home/shunw/eduagents/apps/web
npm run test:unit
npx tsc --noEmit
npx eslint components/chat/session-list.tsx components/chat/message-list.tsx \
  components/chat/__tests__/session-list.test.tsx components/chat/__tests__/message-list.test.tsx \
  components/nav/recent-sessions.tsx app/chat/page.tsx lib/chat-session-filters.ts

cd /home/shunw/eduagents
PY=/home/shunw/miniforge3/envs/eduagents/bin/python
"$PY" -m pytest tests/unit/test_chat_session_courses.py -q
"$PY" -m ruff check apps/api/src/eduagents_api/routers/chat_sessions.py \
  apps/api/src/eduagents_api/schemas.py tests/unit/test_chat_session_courses.py \
  tests/integration/test_chat_session_courses.py
"$PY" scripts/check_docs.py
git diff --check

# cpu1 独立临时 PG18、独立 Redis、独立 Milvus collection、stub 网关容器内：
python -m pytest tests/integration/test_chat_session_courses.py \
  tests/integration/test_tenant_isolation.py tests/integration/test_task_memory.py -q --tb=short
```

| 验证 | 实际结果 |
| --- | --- |
| 全量前端 | **232 passed** / 39 files，20.14 秒；TypeScript 与相关 ESLint 通过 |
| 课程树交互 | 6 项包含展开/收起、类型隔离、课程内新建、搜索自动展开、置顶去重 |
| 推荐问题公式 | 2 个完整 KaTeX 表达式；点击发送原始问题，非展示字符串 |
| 课程范围单元 | **1 passed**，1.44 秒；非法 ID、标题推测被排除 |
| 隔离 PG18 / Redis / Milvus 回归 | **9 passed**、8 warnings，36.41 秒；总容器任务 43.27 秒 |
| 修复前真实 PG | **1 failed / 8 passed**：辅导重命名实际 500；修复后同组全部通过 |
| 同账号上线后课程聊天 | 11482 ms、3 引用；重命名 200，课程与最近范围均为 AI Agent 应用开发 |
| 同会话追问 | 7147 ms、1 引用，保留同一 Session ID；临时测试随后删除 |

在线 Memory 体验使用现有唯一账号、现有 DeepSeek Flash，没有直接伪造 Memory：

| 阶段 | 实际结果 |
| --- | --- |
| 五轮真实课程对话 | 15137 / 15007 / 6543 / 6881 / 10304 ms；同一会话，前四轮正常回答 |
| 第五轮总结 | 返回“当前资料无法支持这个回答”，保存 `refused=true`；保留为实际失败样本 |
| ARQ 自动提取 | 产生 2 条 confused 观察，来源消息 ID 均属于本人该会话 |
| 课程隔离召回 | AI Agent 范围 2 条，深度学习范围 0 条 |
| 同会话跟进 | 11478 ms，成功；更明确的自然问法复测 9493 ms、2 引用，未修改检索门槛 |
| 新会话历史记忆召回 | 5840 ms，实际调用 `search_learning_memories`，准确读取两条历史困惑 |
| 删除后继续原召回会话 | 5012 ms，检索返回空；持久化 generation=2、dependencies={}、审计 reason=memory_changed |

这验证来源、课程隔离与撤销后的继续执行，不代表所有提取或问答质量都通过。
Memory 没有修改 BKT 掌握度；没有以召回结果直接完成正式计划任务。
新版本真实浏览器已确认推荐公式完整显示、会话恢复正确绑定课程、课程导航可点击。
最后的文件夹布局也已在真实浏览器验证：展开 AI Agent 课程、课程内新聊天正确绑定资料范围，
切到辅导讲解并打开题目入口；`/api/tutor/entrypoints` 为 200，已有正式任务/错题入口正常加载。
账号和密码沿用此前授权的账号，没有再次重设密码或新建线上用户。

对有 request_id 回执的 10 个在线聊天/Memory 请求，PG UsageLog 记录 **47 次物理调用、
1.029812 元供应商用量成本**。此统计不含无法用这组请求 ID 关联的 ARQ 反思、其他体验或增强请求，
不能与整个钱包差额等同。用量账本保留，不通过删除聊天抹掉真实消费记录。

隔离测试启动器的早期失败已记录：一次错误把整数 SMTP_PORT 置空，一次遗漏项目的
pytest `asyncio_mode=auto`，一次继承了正式注册/限流配置，另一次临时 PG 在重启窗口尚未就绪。
这些是测试环境启动问题；最终使用白名单环境、独立 PG、完整项目 pytest 配置后执行上述 9 项。
没有在真实用户数据库注册测试用户，临时 PG/Redis/collection 随测试清理。

### 测试数据清理与部署

用户已明确要求删除测试对话及其记忆。清理按源脚本、回执、消息 ID 和会话 ID，
不是按主题或日期批量判断：27 条旧会话均有测试来源，其中 12 条带明确评测批次标记；
另有本轮 Memory 验证的 2 条、上线后课程验证的 1 条，共 **30 条测试会话**。
用标准 DELETE 接口清理其消息、附件、对应 Harness 归档和 Tutor 收据；
**3 条测试记忆**先通过正式 Memory 控制接口撤销，再删除。
还删除 **1 份无资源附件且已确认属于测试辅导的草案**，不改变正式接口对已确认草案的保护语义。

清理复核：测试会话、消息、Memory、提取游标及关联归档均为 0；无关正式任务保留。
普通产品语义仍区分删除聊天与删除长期记忆；本次是用户明确授权同时清理测试内容。
课程、原文件、两份新 PDF、正式 Plan、已有正式学情记录均未因清理被删除。
记忆删除边界保留无原文的 receipt/head/审计，避免旧观察恢复；不承诺供应商、WAL 或外部历史备份同步消失。

API/Worker 镜像 `suwen-ai-backend:e338eb9d6e2b`，Web 课程树镜像 `suwen-ai-web:ed0f34595c1a`。
API+Web 构建 129.85 秒，exit_code=0；最后布局 Web 构建 32.83 秒、exit_code=0，仅切换 Web，后台业务不重启。
当前发布目录 `/home/ubuntu/suwen-ai-app/releases/native-ed0f34595c1a/suwen-course-learning`。
公网 `/api/health/ready` 200，各检查 ok；Schema head 仍 0052，CPU/内存硬配额仍为 0。
首轮切换前后 12 组业务表和 6 条保留 Harness 任务哈希完全一致。

服务器发布目录保留 `deployment.json`、`compose.rollback.json`；最后 Web 可回到此前版本：

```bash
SUWEN_PREVIOUS=/home/ubuntu/suwen-ai-app/releases/native-e338eb9d6e2b/suwen-course-learning
SUWEN_RECEIPT=/home/ubuntu/suwen-ai-app/releases/native-ed0f34595c1a
docker compose -p suwen-ai-app -f "$SUWEN_PREVIOUS/compose.app.yml" \
  -f "$SUWEN_RECEIPT/compose.rollback.json" up -d --no-build web
curl --fail http://127.0.0.1:13000/login
```

回滚只恢复应用版本，不恢复已按用户授权删除的测试记录。全部运维回执及不含原文的汇总仍在
`/home/shunw/.local/share/eduagents-migration/native-live-deploy/`；最终源码 ZIP 排除私有凭据及测试日志。


## 同账号全流程验收及追加修复


本轮在 `https://suwen.adfgt.xyz` 使用现有唯一学习者账号，以 Chromium / Playwright 操作真实页面。没有 Mock API、替代用户或付费新服务，模型使用现有授权的 DeepSeek。浏览器通过已有 SOCKS 网络连接公网 HTTPS。

## 已完成的用户操作

| 流程 | 实际操作与观察 | 状态 |
| --- | --- | --- |
| 登录恢复 | 正常 refresh cookie 恢复，`refresh`、`me` 返回 200；一次 Access Token 过期后自动刷新重发 | 通过；本轮未再次重设密码 |
| 今日 | 打开主要到期复习入口、现有计划任务详情，查看目标、步骤、关联资料；未虚假勾选任务完成 | 通过 |
| 到期复习 | 打开 5 道已有错题队列，检查选项、提交入口与退出确认；保留已有 FSRS 排程 | 通过读取与退出；未替原始用户作答 |
| 课程 | 通过导航打开资料、指南、知识图、正式计划；AI Agent 11 份资料、102 个知识点可见 | 通过 |
| 上传 | 在精确记录 ID 的临时课程上传 Markdown，等待解析、向量化和知识增强；1 份资料就绪、21 个知识点可见 | 通过 |
| 课程对话 | 5 轮自然连续对话，讨论参数校验、权限、幂等与检查点，回答有 8/5/3/3/3 条教材引用；点击引用打开对应原文 200 | 通过本次案例；不是完整 QA 质量评测 |
| 对话恢复 | 退出到成长、设置后重新进入，恢复原会话及课程范围 | 通过 |
| Memory 提取 | 第 5 轮后后台生成 5 条带来源观察，旧困惑过时、新理解有效；记录真实消息 ID | 通过 |
| Memory 纠正 | 网页纠正检查点观察并改为已经理解，Revision 从 1 更新为 2 | 通过 |
| Memory 依赖 | 计划预取记录检查点 Memory ID；纠正后计划代际 1→2、旧归档失效；无关聊天代际仍为 1、归档保留 | 通过本次真实 PostgreSQL 状态核验 |
| 学习计划 | 每天 20 分钟、2 天的课程草案生成，离页后恢复 awaiting_confirmation；纠正记忆后草案仍可查看；返回修改目标取消，原正式计划保留 | 通过草案与恢复；未覆盖原正式计划 |
| 辅导 | 从“辅导讲解”新建、输入导数题、校对确认、获得真实引导；提交推导，老师核对并生成“已解决”复盘 | 通过本次案例 |
| 成长 | 当前状态和历史趋势；后台更新替换旧诊断，统计显示 8 次作答、50% 正确率 | 通过；这些是既有学习记录，并非本轮伪造成绩 |
| 额度 | 查看余额和本轮真实调用流水；没有充值、退款或改写账单 | 通过 |

## 实际修复

1. 练习与复习选项重复 `A.A.`：只在显示时去掉匹配选项位置的原编号，保留原数据与判分字母；题目资料和辅导共用。8 选项使用 G/H，不再发送 7/8。
2. 课程元数据尚未返回时，已选课程却提示“未绑定”：提示当前选中范围，资料到达后显示课程名与就绪数量。
3. 终止出题 SSE 错误仍恢复老蓝图：清除失效 interrupt，保留发起请求用于新任务重试；不反复确认已终止线程。知识点匹配失败明确提示使用课程已有知识点。
4. 用户纠正后的内容仍标“已核对原话”：改为“用户主动纠正”，不把新文字当成原始消息原文。个性化开关补充可访问名称。
5. 导数撇号、Unicode prime 漏识别：修正共用 KaTeX 输入识别和显示规范化；同时验证英文缩写、金额、代码、引用和完整公式边界。未修改教材、Memory 或原始题干。
6. 辅导消息提示显示第 0 层、侧栏显示第 1 层：统一用户看到的层级，从第 1 层开始。

## 未通过的实际案例

- 绑定课程询问“我之前哪些理解、哪些困惑”：Memory 工具已检索到合法历史观察，最终回答仍被教材证据审核拒答。原因在 QA 事实来源校验只接纳教材/网页来源，个人学习历史不能直接充当教材引文；本轮没有绕过来源校验，列为端到端失败。要区分个人学习历史答复与教材知识断言的证据契约。
- 自定义复合主题的蓝图把多个概念合成一个未存在的 KC，生成末尾报 `QUIZ_KC_REQUIRED`。没有放宽课程隔离或制造 KC。本轮修复恢复循环和错误说明，自动选点质量仍需处理。
- 一次出题确认后离页，公网 SSE 断开；服务器记录 `harness_thread_connection_close_failed`。实际日志显示 AnyIO cancel scope 在最终 Save/连接清理中再次取消，线程留在 running，重确认报 `HARNESS_NOT_PAUSED`。本轮修复前端退出死循环，后台取消落盘与断线继续执行边界仍未修复；不算原生恢复通过。
- 模型的幂等示例用 `exists → insert` 简化了实现，缺少明确的并发唯一约束；应按教材补足事务和唯一约束。20 分钟建议总时长为 20 分钟，但文字开头的概述与细分时长存在小幅不一致。

本报告区分浏览器操作、数据库状态核验及前端回归；不以接口 200 代替回答质量，也不将浏览器选择器失败算成产品故障。Next.js 导航取消的预取请求单独记录；业务 SSE 不完整属于实际断线案例。

## 补充验收结果

普通出题在临时课程“权限隔离”主题下成功生成 1 道单选题，并在网页实际提交：故意选越权访问选项 A，判错并给出参考答案 B，掌握度 0.30→0.24；点击“重练本次错题”改选 B，判对，0.24→0.67。两次作答均只涉及临时课程知识点，原计划的结构哈希保持不变。未替用户提交已有的 5 道复习题；复习页实际观察到日队列 5 道、额外 1 道排队，没有伪造 FSRS 作答结果。

关闭个性化后，在新建的通用对话询问历史困惑，模型读取 Memory 工具的 disabled 状态，说明没有可读取的匹配记录，没有注入此前 Memory。之后已恢复开关。单条删除的数据库对照：使用该 Memory 的新聊天代际 1→2、Archive 清空；未使用它的原聊天代际仍为 1、Archive 保留。

另有真实失效边界未解决：关闭个性化后，重新从历史列表打开此前辅导，题干仍在，但对话与复盘为空；`GET /api/tutor/<本轮线程>` 返回 `messages=[]`。源码 `_clean_derived_state()` 清空 `messages/session_summary`，而 Tutor 又把它们当作业务历史存储。界面“历史仍保留”说明与该行为不一致，需要把展示历史和重建模型上下文分离。本轮没有重构 Harness 或绕过撤销保护，不算辅导关闭个性化后的历史恢复通过。

公式修复已真实发布并重新从侧栏打开相同题目：标题、题干和侧栏共 9 处 KaTeX 公式，错误数 0。这里证明完整数学标记与导数记号的前端显示；不承诺任意未标记的自然语言、OCR 损坏公式均可自动恢复。编辑输入框保留源码，用户步骤本来已经调用 MathText，未标记的代数推导仍作为普通文字显示。

手机视口 390×844 已检查输入区、推荐公式和课程历史抽屉；可打开“打开会话列表”，清理后的列表显示 0 个会话，3 个原有课程保留。

## 实际命令与结果

```bash
cd /home/shunw/eduagents/apps/web
npm run test:unit -- --reporter=dot
npx tsc --noEmit
npx eslint lib/katex.tsx lib/__tests__/katex.test.ts \
  components/chat/__tests__/model-markdown.test.tsx \
  components/chat/chat-toolbar.tsx components/chat/__tests__/chat-toolbar.test.tsx \
  components/tutor/tutor-workspace.tsx
```

最终前端回归 **42 个文件、242 项通过**，约 25.32 秒；TypeScript 与上述 ESLint 返回 0。期间新增导数回归曾发现英文缩写闭合 `$` 被错配，已修复并重跑；报告只记录最终通过，不隐藏中间失败。出题错误恢复、来源说明等更早批次 ESLint/TypeScript 同样通过。没有把过去的 PostgreSQL/Harness 集成测试当成本轮重跑结果。

真实浏览器操作由私有运维脚本 `app_user_driver.js` 执行，命令及 HTTP/SSE 回执写入私有文件；没有将 Token、密钥或完整 Memory 文本提交 Git。生产数据库核验由 `remote_stdin.py verify_app_user_cleanup.py --container suwen-ai-app-api-1 --timeout 45` 执行，断言原 Plan 哈希及数量，并查询真实 Milvus 的临时课程点位。

## 调用链与部署

- 普通对话：Composer → `/api/chat` → 原生 Chat/Harness → Memory 工具或按课程检索 → 授权资料与答案校验 → ChatMessage/HarnessSession 保存。
- 反思：第 5 轮触发 ARQ → 按来源消息范围提取 → LearnerInsight/head/cursor → 异步 Memory 向量预计算；控制 API 使用用户事务锁与版本检查。
- 计划：网页表单 → `/api/plans` → Guided Plan 预取 Memory、教材研究、原生运行 → awaiting_confirmation → 页面恢复与取消；本轮未替换正式 Plan。
- 出题：QuizForm → `/api/quiz` → 原生蓝图确认 → `/api/threads/<id>/resume` → 题目校验/落库 → `/api/quiz/<id>/attempts` → 实际判分与学习证据。
- 辅导：网页新题 → manual draft → confirm → Tutor turns 202 → ARQ/原生 Harness → 持续轮询 200 → 解答核对与复盘。
- 展示：MathText 和 ModelMarkdown 共用 KaTeX 规范化；ChatToolbar 现在也接入 MathText；源码编辑控件保留原字符串。

代码提交：`acad85683622f26ce16926badd705a69f2237eab`、`c881c5b9855bb75ae563c42122e15150911a6574`、`b79d1bb84f1fa253819e7ce862812a58751a59a9`。Web 已实际发布 `suwen-ai-web:b79d1bb84f1f`；API/Worker 保持 `suwen-ai-backend:e338eb9d6e2b`。PostgreSQL Schema 未修改，仍为 0052，没有执行数据结构迁移或添加资源配额。

ARM64 cpu1 的 Web 镜像真实 `docker compose build web`、TypeScript 和静态页面生成均完成，发布后登录页 200。发布目录 `/home/ubuntu/suwen-ai-app/releases/native-b79d1bb84f1f/suwen-course-learning`，原文件仍共用 objects 目录。可用该 release 上级的 `compose.rollback.json` 和 deployment 记录回到上一个 Web 版本，回滚不恢复已授权清理的测试数据。

## 调用成本与口径

本轮用量表 92 行：90 行 actual、2 行 unknown。90 个有延迟的实际物理模型请求，P50 911.5 ms、P95 3628 ms（nearest rank）；这些是跨功能的供应商调用延迟，**不是完整检索或网页端到端 P95**。没有实施同条件顺序/并发检索性能评测，因此不声称性能提升。

记录模型成本合计 1.593882 CNY，余额从 11.5087 到 6.7269，实际额度变化 4.7818，按现有 3 倍规则与逐笔舍入入账。两个 unknown 请求未冒充零消耗成功结果。日志、账单保留实际成本，没有退款、充值或删除用量记录。样本涵盖课程 QA、审核、反思、知识增强、计划、出题、辅导与普通聊天，正常浏览器操作期间最多同时推进独立后台任务，没有压测或无界并发。

## 测试数据清理

本轮精确清理 4 个测试会话、5 条测试 Memory、1 个临时课程与上传文件、1 份临时 Quiz/1 道 Question/2 次 Attempt/1 道 ErrorItem、临时知识点及其掌握度、1 个已确认手工 Tutor 草稿，以及本轮 5 个计划/出题 Harness 线程。聊天与 Memory 优先走本人正式删除 API；不存在 Quiz 删除 API，按本轮 UUID、tenant、kb 校验后在事务中清理，未修改产品的删除权限。

清理后真实数据库：3 门原课程、36 份原文档、2 份原 Quiz、10 道原题、5 次原 Attempt、5 道原 ErrorItem、2 条原掌握度；ChatSession、ChatMessage、LearnerInsight、提取 Cursor 均为 0。原 Plan 仍 active，结构哈希 `37f4783e6d9da1514e6464818eed4ce621fb31aa18bb5cbf2f6946a2b7cae94a`，个性化开关恢复 true。真实 Milvus 查询本轮 kb 的 `count(*)=0`，清理 Outbox 已完成且没有错误。

撤销边界保留无原文的 head/revision/审计记录，容器历史日志与原生 SDK 临时状态仍受原有生命周期约束；不承诺删除测试会话后抹除所有历史日志、WAL 或供应商记录。私有浏览器原始回执在形成不含记忆正文的报告后移除，只保留必要的匿名状态、成本摘要与界面验收截图。

## 三项体验边界收尾补丁

本轮按方案 B 修复 Tutor 展示历史、SSE 断连恢复和蓝图知识点校验。课程 QA 的教材来源核验保持原有要求，没有把个人 Memory 当作教材事实依据。未修改数据库 Schema、Harness 原生执行机制、模型、向量库或资源配额。

| 项目 | 实际改动 | 验证 |
| --- | --- | --- |
| Tutor 历史与模型上下文 | `_clean_derived_state(kind="tutor")` 将当代 `messages/session_summary` 转存至 `display_messages/display_summary`；GET 拼接展示历史与新轮次，新模型输入仍只读取当前消息。重复失效不重复追加已转存轮次 | 单元回归；真实 PostgreSQL、真实 SDK、受控模型验证关个性化后历史与复盘不变、重新执行的实际 messages 不含旧 sentinel、另一用户读取 404 |
| SSE 终态与连接清理 | `complete_cleanup` 使用 AnyIO shield scope、独立 asyncio 清理任务和 shield，保护终态保存、SDK 关闭、池租约与 PG 连接归还；仅短期清理脱离取消范围 | 实际 EventSourceResponse 的 `http.disconnect`、真实原生模型阻塞、真实 PG 锁释放与重试；重复 asyncio cancellation；原生协作取消回归 |
| 孤立 running 恢复 | `PostgresTaskStore.load(check_running=True)` 在获得线程事务锁后原子更新当前 JSON 状态及错误码，并更换旧写入令牌；权限、generation、pending、native archive 不被复制覆盖 | 活跃持锁任务不误判；无锁任务持久化收敛；迟到旧 owner 的 save 被拒绝；pending 可确认；completed 重复确认返回同一题卷 |
| 浏览器离页恢复 | QuizTab 离页取消当前 HTTP stream；重开后查询 `/agents`，保留未确认草案、以原线程 retry 中断任务、resume 重放已完成结果；每轮最多一个状态请求 | React 组件回归覆盖上述三种状态及卸载取消，不使用新的后台 Agent Producer |
| 出题蓝图知识点 | 课程就绪事务读取可用 KC 的规范名称，放入独立 `course_kc_names` 数据字段；蓝图同时遵守目录与本次指定范围，组合不存在的名称在生成前拒绝；用户错误编辑不丢原草案 | 中文复合错误名称→重新选择、跨课程目录隔离、目标范围、规范化、文档为空兼容；最终落库继续核验真实 KC |

核心调用链与位置：

- Memory 控制 → `memory_context.invalidate_contexts/_invalidate_row/_clean_derived_state` → Tutor GET 展示只读历史；`TutorTools.input/_turn_context` 只使用当前代际数据。
- `threads.stream_task_run` → `HarnessRuntime.stream_task` → `AgentTask.stream/run` → 原生 `HarnessGateway`；断连后 `complete_cleanup` 完成 checkpoint 与资源释放，再向上传播取消。
- `/agents`、resume、retry → `PostgresTaskStore.load(check_running=True)` → PG 线程锁探测与条件更新；执行仍经原有 `_thread_lock`、用户事务锁、owner 和 context_generation fencing。
- QuizForm → `routers.quiz.create_quiz/_course_kc_catalog` → 原生模型的结构化任务输入 → `QuizTools.submit_blueprint/_blueprint_errors` → 用户 confirm → 生成/审查 → `finalize_quiz` 再次核验与幂等落库。

关键源码：`apps/api/src/eduagents_api/memory_context.py:62`、`routers/tutor.py:85`、`harness_runtime.py:121` 与 `:257`、`routers/quiz.py:150`、`packages/core/src/eduagents_core/harness/cleanup.py:8`、`harness/task.py:91`、`education/quiz.py:322`、`apps/web/components/practice/quiz-tab.tsx`。

实际本机命令：

```bash
cd /home/shunw/eduagents
LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib \
  /home/shunw/miniforge3/envs/eduagents/bin/python -m pytest tests/unit -q --tb=short
python scripts/check_docs.py
cd apps/web
npm run test:unit
npx tsc --noEmit
npx eslint components/practice/quiz-tab.tsx components/quiz/quiz-parts.tsx \
  components/practice/__tests__/quiz-recovery.test.tsx app/quiz/quiz-flow.ts app/quiz/quiz-flow.test.ts
```

后端全量 **1217 passed、25 skipped**，168.29 秒；前端 **43 个文件、247 passed**，27.11 秒；TypeScript、改动文件 Ruff/ESLint、git diff 检查与 13 篇规范文档检查通过。25 个跳过项保留各自的真实环境/显式启用条件，不能算通过。

服务器集成测试使用临时 PG18 容器、唯一测试数据库、非超级用户且不可绕过 RLS 的应用角色，以及独立 Redis。模型使用可控 Gateway，执行仍为真实 `deepseek-harness-sdk/runtime-bin 0.2.2rc2`；测试镜像只获得白名单测试环境，不携带在线模型密钥。执行：

```bash
python -m pytest tests/integration/test_memory_context.py \
  tests/integration/test_harness_disconnect.py tests/integration/test_harness_recovery.py \
  tests/integration/test_quiz_kc_loop.py tests/integration/test_tutor_async.py -q --tb=short
```

`a697a3c` 后端镜像实跑 **31 passed**，123.48 秒。最终 Web 发布镜像重新构建导致 image ID 与此前镜像不同，第一次发布检查在任何服务替换前拒绝继续；最终整套发布镜像 `10eafc98dab9` 另行实跑同一集成命令，**31 passed**，121.10 秒，以该镜像的最终结果作为发布依据。

中间失败已保留：旧协作取消用例期待 cancelled，改为区分连接中断与用户取消后通过；一个旧控件关闭测试在清理完成前等待 cancellation，调整为先核验槽位保留再允许关闭；新增 ASGI 测试第一次遗漏 method，补全实际 POST scope 后通过；新增前端测试有两处 TypeScript 类型错误，修正后全量检查通过。没有把这些失败记作模型质量提升或通过结果。

尚存边界：此前版本已经物理清空的 Tutor 历史无法由新字段恢复；已流出的文字无法撤回；断连采用可恢复中断而非保证继续后台生成；个人学情回顾仍不能绕过教材 QA 的来源要求；字段改动不代表删除全部日志、原始聊天、WAL 或供应商记录。关闭个性化保留可见历史，与删除聊天是不同操作。


### 本轮公网验证、部署与保留数据

`10eafc98dab9b1f1e9c2b89f3d3c74272f1c5392` 已推送并部署。API、Worker 和 Web 均为该提交的镜像，current 为 `/home/ubuntu/suwen-ai-app/releases/native-10eafc98dab9/suwen-course-learning`。发布前最终镜像实跑 31 项 PG/SDK 测试；正式服务就绪检查通过，Schema 仍为 0052。没有增加内存/CPU 配额，没有迁移或重建向量索引。

原账号的真实 Chromium 页面完成两轮辅导：手工确认题目、获得提示、提交自己的 `1+1=2` 解答、独立核验及生成复盘。随后浏览器补测出现 TLS、静态资源请求超时/连接重置；临时 SSH 隧道同样中断。这些浏览器补测未算通过。公网 HTTPS 的 curl 客户端继续使用同一账号的正常 Refresh/Access Session 完成以下验证，没有使用 Mock 路由或更换账号：

- 关闭个性化后，GET Tutor 的 **4 条消息与复盘完全一致**。真实 PG 显示 generation 从 1 到 2、native archive 清空、模型 messages 为 0、display_messages 为 4、display_summary 保留；原有其余六个 Harness 任务的已记录状态/代际/归档信息不变。开关已恢复开启。
- 复合主题“工具参数校验、权限隔离和稳定业务幂等键”成功产生三项合法蓝图，名称为“工具参数与执行 / 工具错误与幂等 / 工具错误与幂等”；未将复合主题当成新增 KC。
- 确认后主动关闭公网 SSE（curl 3 秒连接截止，退出码 28），任务实际收敛为 **failed / HARNESS_INTERRUPTED**。第一次状态读取遇到 TLS EOF，重试读取后恢复；没有重新创建蓝图。
- 原线程 retry 成功保存 **3 道题**；再次 resume 返回同一 Quiz ID `17e7a5b0-2034-4507-b3ae-bbb2ffe6e216` 和三道题，未产生第二份题卷。

这轮不能宣称完整浏览器重开流程在公网通过；该状态恢复另有四项 React 组件回归及真实 PG/SDK 回归。公网 API 的成功也不代表网络问题已解决或所有课程问题都能生成高质量题目。

本轮产生 16 条 actual 物理模型用量记录，模型均为 deepseek-flash，记录成本合计 **0.261450 CNY**；额度从 **6.7269 到 5.9424**，按原有倍率和逐笔舍入扣账。未删除用量、充值或退款。这不是性能对比评测。

测试会话通过本人 Chat 删除 API 清理；无新增长期 Memory。精确清理本次 1 个 Quiz / 3 道 Question、对应 Harness 任务、1 个已确认手工 Tutor draft；Chat 删除已清理对应 Tutor receipts，额外移除 2 个该测试任务的 ARQ 缓存键。未修改产品的草稿锁定或删除权限，未删除历史业务数据。

清理后 **13 个业务表的数量和整表 JSON 内容哈希与测试前全部一致**：3 KB、36 Document、5910 Chunk、1 Plan、2 Quiz、10 Question、5 Attempt、5 ErrorItem、2 MasteryRecord；ChatSession / ChatMessage / LearnerInsight / Memory Cursor 均为 0。原 Plan 仍 active，结构 SHA256 `37f4783e6d9da1514e6464818eed4ce621fb31aa18bb5cbf2f6946a2b7cae94a` 不变。个性化恢复 true。临时测试数据库、Redis 和 canary 容器由各自启动/fixture 清理；临时本机浏览器与 SSH 端口转发已关闭。

应用回滚不涉及 Schema 或用户数据恢复：

```bash
SUWEN_OLD=/home/ubuntu/suwen-ai-app/releases/native-b79d1bb84f1f/suwen-course-learning
SUWEN_RELEASE=/home/ubuntu/suwen-ai-app/releases/native-10eafc98dab9
docker compose -p suwen-ai-app -f "$SUWEN_OLD/compose.app.yml" \
  -f "$SUWEN_RELEASE/compose.rollback.json" up -d --no-build api worker web
curl --fail http://127.0.0.1:18000/api/health/ready
python3 - <<'PYCODE'
from pathlib import Path
import os
root = Path('/home/ubuntu/suwen-ai-app')
link = root / 'current.rollback.next'
link.unlink(missing_ok=True)
link.symlink_to(root / 'releases/native-b79d1bb84f1f/suwen-course-learning', target_is_directory=True)
os.replace(link, root / 'current')
PYCODE
```

回滚恢复上一版 API/Worker/Web，不能恢复已经按授权删除的测试数据，也会恢复上一版的三项已知边界。没有备份包含 Memory 的旧 archive。私有运维目录只保留必要的匿名状态/成本/测试回执；原生日志、数据库 WAL 和供应商记录仍遵循其原有生命周期。


## 课程作为学习项目的界面实现

参考 [OpenAI 官方 Projects 说明](https://help.openai.com/en/articles/10169521-using-projects-in-chatgpt)，借鉴侧栏创建、项目菜单、资料与对话聚合、重命名、置顶与会话移入/移出。按用户选择，复用现有课程作为学习项目，不增加独立项目数据库或另一套 Agent Runtime。项目自定义系统指令、共享对话等功能不在本轮范围。

新增课程编辑对话框，复用于对话侧栏、课程卡片和课程工作区。提供创建、编辑名称/学科、打开工作区、课程内新对话、当前浏览器置顶、确认删除。只读机构课程不显示编辑/删除；后端仍核验所有者/机构管理员。新建后进入课程对话页，资料、指南、知识图与正式计划沿用既有入口。

新增课程对话 tab 和本人会话归类。移动保留原消息、引用、Tutor 收据及 Harness 归档；当前检索来源仍由对话顶部选择，防止把旧教材证据改写为新课程来源。归类、当前检索来源是不同字段，界面移入对话框明确说明。归类持久化于 PostgreSQL，移出后不会被旧消息自动重新归入。

课程对话从服务端按课程过滤，并用 updated_at / id 游标分页读取。它不只筛选全局最近 100 条，较早课程记录可继续加载；按 ID 打开旧会话先读取授权元数据。课程名称变更同步刷新侧栏、卡片、工作区及最近课程；最近课程缓存按用户隔离，避免换账号后使用上一个用户的名称。

Schema 增量 `0053_chat_course_assignment` 给 chat_sessions 增加 nullable course_id（FK 删除时 SET NULL）和 course_assigned（默认 false）。旧行继续历史来源推断；只改变显式移动的记录。迁移适配 0001 使用当前 ORM metadata 的实际行为，校验已有列与 FK、统一约束名，不重写已发布的初始迁移。旧应用写入原有字段仍可继续，回滚应用不需要删除新增列或归类数据。

新增回归覆盖创建/编辑保存失败、置顶用户隔离、只读课程菜单、明确删除确认、对话移入、工作区过滤和分页、导航改名/换用户缓存。真实 PG 回归另覆盖旧归档/原文不变、跨用户拒绝、显式移出、课程删除保留聊天、历史课程分页、机构成员只读与退组隔离，以及模拟 0052 旧字段升级的原文/旧写入兼容。

首轮真实 PG 有 22 项通过、1 项失败：移动对话的 SELECT FOR KEY SHARE 被 UPDATE RLS 过滤，导致只读机构成员收到 404。改为普通授权读取，并由 FK/23503 冲突处理课程并发删除；未放宽机构编辑权限。该失败不作为通过结果。

### 本轮实际调用链与源码

| 操作 | 调用链 | 关键源码 |
| --- | --- | --- |
| 创建、修改课程 | 侧栏 / 课程卡片 / 工作区 → CourseEditor → POST / PATCH kb → 原课程授权与 PostgreSQL → coursesChanged 刷新导航 | `components/courses/course-editor.tsx:12`、`course-actions.tsx:22`、API `routers/kb.py:154` / `:296` |
| 课程对话列表 | CourseChatsTab → 按 course_id 的会话查询 → 授权过滤 / updated_at + id 游标 → 旧会话授权元数据 → 原聊天恢复 | `components/courses/course-chats-tab.tsx:12`、API `routers/chat_sessions.py:118` / `:173`、`app/chat/page.tsx:376` |
| 移入、移出 | SessionList → MoveCourseDialog → PATCH session/course → 本人会话与当前可读课程 → 保存显式归类 → 更新侧栏 | `components/chat/move-course-dialog.tsx:9`、`app/chat/page.tsx:673`、API `routers/chat_sessions.py:229` |
| 删除课程 | CourseActions → 明确确认 → 原 DELETE kb / 清理 Outbox → FK SET NULL → 保留原聊天 | `components/courses/course-actions.tsx:22`、API `routers/kb.py:314`、`models.py:1192` |
| 置顶、最近访问 | 当前用户的 localStorage → 原存储事件 → 导航重排 / 刷新 | `lib/course-workspaces.ts`、`components/nav/recent-courses.tsx:18` |

前端路径相对 `apps/web`，API 路径相对 `apps/api/src/eduagents_api`。工作区在 `app/courses/[kbId]/page.tsx:298` 挂载课程对话 tab；现有资料、指南、知识图与计划仍由原组件提供。没有引入另一套项目资料归属、系统指令、模型运行机制或向量库。

### 测试命令与真实结果

本轮本机执行：

```bash
cd /home/shunw/eduagents
LD_LIBRARY_PATH=/home/shunw/miniforge3/envs/eduagents/lib \
  /home/shunw/miniforge3/envs/eduagents/bin/python -m pytest tests/unit -q --tb=short
python scripts/check_docs.py
git diff --check
cd apps/web
npm run test:unit
npx tsc --noEmit
```

后端 **1217 passed / 25 skipped**，175.24 秒；前端 **45 个文件 / 255 passed**，28.57 秒。TypeScript、改动文件 Ruff / ESLint、13 篇规范文档和 diff 检查通过。25 个跳过项保留原环境或显式启用条件，没有算通过；没有因最后只补报告而重复执行全部模型回归。

最终 `df880882a5cb` 后端发布镜像在独立真实 PostgreSQL 18、Redis、不可绕过 RLS 的应用角色及真实 Harness SDK 上执行：

```bash
python -m pytest tests/integration/test_course_workspaces.py \
  tests/integration/test_chat_session_courses.py \
  tests/integration/test_memory_context.py \
  tests/integration/test_harness_recovery.py \
  tests/integration/test_tenant_isolation.py -q --tb=short
```

结果 **23 passed**，pytest 95.31 秒；包含安装测试依赖的整个容器命令 102.24 秒。受控模型没有使用线上密钥；真实 SDK、PG 事务、权限、确认恢复和历史迁移不是 Mock。测试依赖只安装到临时测试容器，不修改正式镜像。

### 同账号公网浏览器体验

真实 Chromium 访问 `https://suwen.adfgt.xyz`，使用原唯一账号的正常 Refresh Session，没有修改密码。没有拦截或替换网页 API、模型响应。完整最终流程通过：

1. 从对话侧栏新建临时课程，自动进入工作区，打开资料 tab。
2. 编辑名称与学科，工作区及导航同步；置顶后刷新，菜单显示可取消置顶。
3. 通用模式发送一个短问题，真实 deepseek-flash 完成回答并保存两条消息。
4. 从侧栏菜单移入临时课程，课程归类变化而 current_kb_ids 仍为空。
5. 工作区对话列表展示该会话，点击恢复，原消息摘要哈希完全一致。
6. 移出课程，再移入；删除临时课程后本人会话仍可读取、消息哈希不变、归类清空。
7. 通过本人正式删除 API 清理临时聊天；最终课程重复清理返回 404，已在界面删除。

保留真实中间失败：第一次移动 PATCH 发生 `net::ERR_NETWORK_CHANGED`，界面保留选择并显示错误，未算通过；第二次已移动成功，浏览器脚本的链接选择器同时匹配导航与工作区两处链接而失败，改为选择工作区链接后完整通过。最终操作没有新增运行时页面异常。导航切换仍记录若干主动取消的 ERR_ABORTED；此前公网 TLS / 网络切换问题没有被宣称彻底解决。

三次实际短聊天共 **3 条 actual 物理模型调用**，模型成本合计 **0.014338 CNY**，单次供应商延迟 402–755 ms；额度 **5.9424 → 5.8995**，沿用原倍率与逐笔舍入。保留账单，没有退款或删除用量；该样本不能用于宣称系统性能提升。无新增提取 Memory，测试浏览器已关闭，最后一次测试 Refresh 令牌链通过正式 logout 撤销，私有凭据文件已移除。

清理后 13 个业务表的数量及 JSON 内容哈希与本轮测试前 **全部一致**：3 KB、36 Document、5910 Chunk、1 Plan、2 Quiz、10 Question、5 Attempt、5 ErrorItem、2 MasteryRecord；ChatSession / ChatMessage / LearnerInsight / Memory Cursor 均为 0。比较使用 `md5(string_agg(to_jsonb(t)::text, E'\\n' ORDER BY to_jsonb(t)::text))`。原正式 Plan 仍 active，结构 SHA256 `37f4783e6d9da1514e6464818eed4ce621fb31aa18bb5cbf2f6946a2b7cae94a` 不变，个性化仍为 true。未修改原课程、原资料或正式学情。

### 已部署 Schema 与应用回滚

实现提交 `243cd5e09e0a102c7f6565b3f04ff5379a80b0c1`，迁移兼容回归 `4f43e7ff8497f90c51ed7c6e445cac157ad04bb5`，最终权限修正 / 发布源码 `df880882a5cb904205ef9a637999d50448b952c8`。报告提交在上述源码之后，不要求因报告更新重建应用镜像。

cpu1 ARM64（4 vCPU / 24GB）的 API、Worker、Web 已全部部署 `df880882a5cb`。current 为 `/home/ubuntu/suwen-ai-app/releases/native-df880882a5cb/suwen-course-learning`。发布前真实构建、23 项最终镜像集成和临时 canary 就绪通过；正式 PostgreSQL、Redis、Milvus、Worker、Harness 与向量漂移检查均 ok。没有设置容器内存或 CPU 上限，临时 PG / Redis / canary 已清理。

生产 Alembic 已到 **0053**，真实读库核验新增两列。首次应用角色执行迁移因不是表 owner 被拒绝；随后使用服务器已有 PG 管理员和临时 0600 配置执行同一镜像的 `alembic upgrade head` 成功。未提升应用角色权限，临时管理员文件已删除；未删除历史数据或迁移向量。

0053 只新增 nullable course_id 外键及默认 false 的 course_assigned；既有记录继续按历史来源推断，未做猜测性批量归类。迁移同时兼容旧 0052 表和从零重放时 ORM 已含新列的实际建表行为。机构只读成员能将自己的会话归入当前可读课程，不能因此编辑课程。

回滚恢复上一个 API / Worker / Web，保留增量列和用户归类数据。旧应用写入原字段的真实 PG 回归已通过，**不要执行 0053 downgrade 删除归类数据**：

```bash
SUWEN_OLD=/home/ubuntu/suwen-ai-app/releases/native-10eafc98dab9/suwen-course-learning
SUWEN_RELEASE=/home/ubuntu/suwen-ai-app/releases/native-df880882a5cb
docker compose -p suwen-ai-app -f "$SUWEN_OLD/compose.app.yml" \
  -f "$SUWEN_RELEASE/compose.rollback.json" up -d --no-build api worker web
curl --fail http://127.0.0.1:18000/api/health/ready
python3 - <<'PYCODE'
from pathlib import Path
import os
root = Path('/home/ubuntu/suwen-ai-app')
link = root / 'current.rollback.next'
link.unlink(missing_ok=True)
link.symlink_to(root / 'releases/native-10eafc98dab9/suwen-course-learning', target_is_directory=True)
os.replace(link, root / 'current')
PYCODE
```

边界：置顶只在当前浏览器按用户保存；移动归类不改变原教材检索来源；本轮资料 tab 验证入口与现有文档加载，没有重新上传全套教材或跑大规模检索评测。应用回滚未在生产实际执行，依赖已保存的上一版本镜像与 release；兼容性另由真实 PG 迁移回归核验。
