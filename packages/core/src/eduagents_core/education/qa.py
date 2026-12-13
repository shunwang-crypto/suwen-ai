"""Educational domain policies and tools for the native agent runtime."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from ..gateway.base import (
    BudgetExceeded,
    Tier,
)
from ..logging import get_logger
from ..moderation import get_moderator, minor_system_guard
from ..retrieval.sanitize import sanitize_retrieved_text
from .answer_citations import citation_markers, replace_citations, review_citations
from .context import QaState
from .prompts import load_review_prompt
from .toolkit import STRINGS, TEXT, EducationTools, schema

log = get_logger("qa_tools")

_MAX_WEB_RESULTS = 14
_ANSWER_TEXT = {"type": "string", "maxLength": 128_000}
_CITATION_MARKER = re.compile(r"\[\s*来源\s*(\d+)\s*\]")
_TECHNICAL_IDENTIFIER = re.compile(r"`([A-Za-z_]\w*(?:[.-][A-Za-z_]\w*)+)(?:\([^\n`]*\))?`")

# 触发 web 补充倾向的时效性/搜索意图关键词 (规则路由, 命中即不调 LLM)

# direct 路径普通助教 prompt。文案对齐 apps/api routers/chat.py 的 _SYSTEM_PROMPT;
# core 不得反向依赖 apps, 故此处内联同款文案。
DIRECT_SYSTEM_PROMPT = (
    "你是苏问 AI 课堂的 AI 助教，面向自学者与学生。"
    "回答准确、结构清晰、循序渐进；所有数学表达式必须使用 LaTeX：行内公式严格写成 `$...$`，"
    "块公式严格写成 `$$...$$` 且两个 `$$` 各自独占一行。不要省略闭合定界符，"
    "不要把中文正文放进公式定界符。"
    "不确定的内容明确说明不确定，不要编造。"
)

# 拒答文案对齐 apps/api routers/chat.py 的 _NO_EVIDENCE_ANSWER (敢拒答是产品和玩具的分界)
NO_EVIDENCE_ANSWER = (
    "知识库中没有找到与该问题相关的依据。\n\n"
    "建议：换一种问法、确认文档已完成解析（状态为 ready），"
    "或在不绑定知识库的通用模式下提问。"
)

WEB_NO_RESULTS_ANSWER = "网页搜索暂未返回可用结果。请换一种问法或稍后重试。"

# 画像注入 (F8-A2 "新会话主动关联历史卡点" + "回答深度由画像调制")。
# 摘要文本由 API 层 profile_summary.py 确定性拼装 (不经 LLM), 空串即不注入。
PROFILE_SECTION_TEMPLATE = (
    "\n\n## 学生画像（来自该学生的历史作答与掌握度记录，非本次提问内容）\n"
    "{{PROFILE}}\n"
    "【个性化指令】若本次问题涉及该学生的薄弱点，主动点明并关联其历史卡点"
    "（如“这正是你之前在 X 上失分的地方”）；回答深度按其掌握程度调整：薄弱知识点"
    "从基础与前置概念讲起并补充例子，已掌握的部分点到为止不赘述。"
    "画像仅用于调整讲法，不得替代资料作为事实依据，也不要罗列画像原文。"
    "画像含兴趣标签时，举例与应用情境可自然贴合其兴趣（用其熟悉的场景讲概念），"
    "不得生硬堆砌兴趣词，也不得因此改变知识点本身。"
)


def _normalize_web_url(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
        return urlunsplit(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path.rstrip("/"),
                parsed.query,
                "",
            )
        )
    except ValueError:
        return url.strip()


def _dedupe_web_results(results: list[dict], limit: int = _MAX_WEB_RESULTS) -> list[dict]:
    unique: list[dict] = []
    seen: set[str] = set()
    for item in results:
        url = str(item.get("url", ""))
        key = _normalize_web_url(url) or f"{item.get('title', '')}\n{item.get('content', '')}"
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(item)
        if len(unique) >= limit:
            break
    return unique


def moderate_web_results(state: QaState, raw_results: list[dict]) -> tuple[list[dict], int]:
    # 外部内容过审 (P0-5): web 结果与模型输出同标准 (check_output), 命中整条丢弃 —
    # sanitize 只防指令注入, 不防违法/成人内容被"洗"成带引用的可信答案。
    moderator = get_moderator()
    strict = bool(state.get("minor"))
    results = []
    dropped = 0
    for r in raw_results:
        if not isinstance(r, dict):
            continue
        item = {
            "title": str(r.get("title", "")),
            "url": str(r.get("url", "")),
            "content": str(r.get("content", "")),
        }
        verdict = moderator.check_output(f"{item['title']}\n{item['content']}", strict=strict)
        if not verdict.allowed:
            dropped += 1
            log.warning(
                "qa_web_result_moderated",
                url=item["url"],
                category=verdict.category,
                matched=verdict.matched,
            )
            continue
        item["content"], _ = sanitize_retrieved_text(item["content"][:12000])
        item["title"], _ = sanitize_retrieved_text(item["title"])
        results.append(item)
    return results, dropped


class QuestionAnswerTools(EducationTools):
    """Evidence gathering and checked answer submission, selected by the agent."""

    max_tokens = 16_384
    repair_max_tokens = max_tokens

    def __init__(self, deps, record, emit):
        super().__init__(deps, record, emit)
        self.tier = Tier.strong if self.state.get("answer_tier") == "strong" else Tier.standard
        self.add_learning_context()
        self.add_evidence_tools(web=self.state.get("requested_route") != "kb")
        self.add(
            schema(
                "submit_answer",
                "提交最终回答、已检索来源 id 和至多三个追问建议；校验失败后修正。",
                {"answer": _ANSWER_TEXT, "source_ids": STRINGS, "followups": STRINGS,
                 "insufficient_evidence": {"type": "boolean", "description": "已实际检索，但资料不能回答此问题时设为 true。"}},
                ("answer",),
            ),
            self.submit,
        )
        fast_course = (
            self.state.get("requested_route") != "web"
            and self.state.get("response_mode", "fast") == "fast"
            and "search_knowledge_base" in self.handlers
        )
        self.repair_failed_submission = fast_course and deps.settings.gateway_mode in {"live", "record"}
        self._local_course_search = (
            fast_course and deps.settings.retrieval_local_evidence and bool(deps.settings.ollama_chat_model)
        )
        question = self.state.get("query") or ""
        parts = [part for part in re.split(r"[？?]+", question) if part.strip()]
        multi_part = len(parts) > 1 or bool(re.search(r"(?:并|同时|还要)(?:说明|解释|给出)", question))
        if self._local_course_search and not multi_part:
            self.add(schema("submit_quoted_answer", "挑选足以直接回答原问题的最少教材原句。"
                            "只选真正说明所问原因、定义或方法的原句。均不足以作答时返回空列表，继续阅读其余来源。",
                            {"source_ids": STRINGS}, ("source_ids",)), self.submit_quoted)
        self._submissions = 0
        self._prefetched = False
        self._verification_errors = []

    async def prepare_context(self):
        if (
            not self._local_course_search
            or self.deps.settings.gateway_mode not in {"live", "record"}
        ):
            return
        if self.state.get("kb_searched"):
            self._prefetched = True
            return
        question = self.state.get("query") or ""
        if not question.strip():
            return
        await self.handlers["search_knowledge_base"]({"queries": [question]})
        self._prefetched = self.state.get("kb_searched", False)

    def should_repair_tool_call(self):
        has_quote = any(item.get("matched_quote") for item in self.state.get("evidences") or [])
        needs_search = self._local_course_search and not self.state.get("kb_searched")
        return self.record.status == "running" and bool(
            self._prefetched or self._submissions or self.state.get("qa_section_loaded") or has_quote or needs_search
        )

    async def search_kb(self, args):
        question = self.state.get("query", "")
        original_key = " ".join(question.split())[:256].casefold()
        attempted = self.state.get("_retrieval_queries", {}).get("kb", {}).get(original_key)
        if question and self.deps.settings.retrieval_local_evidence and not self.state.get("kb_searched") and not attempted:
            # Answer the original question first. A follow-up tool call can broaden it with rewrites.
            args = {"queries": [question]}
        result = await super().search_kb(args)
        load_section = self.deps.section_sources
        if load_section is None or self.state.get("qa_section_loaded") or not self.state.get("kb_searched"):
            return result
        ranked = self.state.get("evidences") or []
        for anchor in ranked:
            parts = anchor["heading_path"].split(" > ")
            for index, name in enumerate(parts):
                if len(name) < 2 or not any(
                    mention in question for mention in (f"{name}一节", f"{name}小节", f"「{name}」", f"“{name}”")
                ):
                    continue
                rows = await load_section(self.state, anchor, " > ".join(parts[: index + 1]))
                if not rows:
                    continue
                rows = [item for item in rows if item.get("doc_id") == anchor["doc_id"]
                        and item.get("kb_id") == anchor["kb_id"]
                        and (item.get("heading_path") == " > ".join(parts[:index + 1])
                             or str(item.get("heading_path", "")).startswith(" > ".join(parts[:index + 1]) + " > "))]
                valid = await self.validated_evidence(rows)
                ids, dropped = self.evidence.merge(valid, key="section:" + anchor["doc_id"])
                if not ids:
                    continue
                self.state["qa_section_loaded"] = True
                self.trace(type="retrieval", stage="section_context", returned=len(ids), dropped=dropped)
                return {**result, "sources": self.evidence.context_sources([
                    {"id": item["chunk_id"], "title": item["heading_path"], "text": item["text"][:700]}
                    for item in self.state["evidences"]
                ])}
        return result

    def repair_tool_call(self):
        """Resume the evidence-backed answer when the model ends without submitting it."""
        route = self.state.get("requested_route")
        if not route and "search_knowledge_base" in self.handlers and not self.state.get("web_queries"):
            # An implicitly bound course uses the same evidence contract as an explicit KB request.
            route = "kb"
        if route == "kb" and "search_knowledge_base" in self.handlers:
            search_tool, searched = "search_knowledge_base", self.state.get("kb_searched")
            limit = 24 if self.state.get("qa_section_loaded") else 16
            sources = [
                {"id": item["chunk_id"], "heading": item["heading_path"], "text": item["text"][:700],
                 **({"matched_quote": item["matched_quote"]} if item.get("matched_quote") else {})}
                for item in self.state.get("evidences", [])[:limit]
            ]
        elif route == "web" and "web_search" in self.handlers:
            search_tool, searched = "web_search", self.state.get("web_queries")
            sources = [
                {"id": item["url"], "heading": item["title"], "text": item["content"][:700]}
                for item in self.state.get("web_results", [])[:8]
            ]
        else:
            return None
        if not searched:
            return search_tool, {"question": self.state["query"]}, {
                "type": "object", "additionalProperties": False, "required": ["queries"],
                "properties": {"queries": {"type": "array", "minItems": 1, "maxItems": 2,
                                           "items": {"type": "string"}}},
            }
        if route == "kb" and "submit_quoted_answer" in self.handlers and not self.state.get("qa_quotes_checked"):
            active_ids = {item["chunk_id"] for item in self.state.get("evidences", [])}
            quotes = {cid: text for cid, text in self.answer_quotes().items() if cid in active_ids}
            if quotes:
                return "submit_quoted_answer", {"question": self.state["query"], "quotes": quotes}, {
                    "type": "object", "additionalProperties": False, "required": ["source_ids"],
                    "properties": {"source_ids": {"type": "array", "maxItems": min(2, len(quotes)),
                                                  "items": {"type": "string", "enum": list(quotes)}}},
                }
        source_list = {
            "type": "array", "maxItems": min(3, len(sources)),
            "items": {"type": "string", "enum": [s["id"] for s in sources]} if sources else {"type": "string"},
        }
        parameters = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "insufficient_evidence": {"type": "boolean"},
                "source_ids": source_list,
                "answer": _ANSWER_TEXT,
            },
            "required": ["insufficient_evidence", "source_ids", "answer"],
        }
        return "submit_answer", {
            "question": self.state["query"],
            "sources": sources,
            "verification_errors": self._verification_errors,
            "instructions": (
                "只输出 JSON，字段为 answer（文本）、source_ids（字符串数组）、insufficient_evidence（布尔值）。"
                "逐项回答原问题，按用户要求保留必要的推导和示例。"
                "修正 verification_errors，删去缺少依据或没有被问到的细节。"
                "只选择支撑结论的来源，正文用 [来源 1] 等标记，按 source_ids 的顺序编号。"
                "若只能回答一部分，说明缺少哪部分依据。全部无法回答时设 insufficient_evidence=true、source_ids=[]。"
            ),
        }, parameters

    def prepare_turn(self):
        self.reset_evidence()
        self.state["cited_evidences"] = []
        for key in ("evidences", "web_results", "web_queries", "followups"):
            self.state[key] = []
        self.state["refused"] = False
        self.state.pop("refusal_reason", None)
        self.state["kb_searched"] = False
        self.state["qa_section_loaded"] = False
        self.state.pop("qa_quotes_checked", None)
        self.state.pop("qa_rejected_quote_ids", None)
        if self.state.get("profile_summary"):
            self.trace(
                type="profile",
                weak_points=self.state.get("profile_weak_points") or [],
                chars=len(self.state["profile_summary"]),
            )

    def policy(self):
        prompt = self.teaching_policy("qa") + super().policy() + DIRECT_SYSTEM_PROMPT
        prompt += "引用在正文标注 [来源 N]，N 与 submit_answer 的 source_ids 列表顺序一致，只列实际支撑结论的资料。"
        prompt += "已检索到片段但内容无法回答时，提交 insufficient_evidence=true 和空 source_ids。"
        if self.state.get("profile_summary"):
            prompt += PROFILE_SECTION_TEMPLATE.replace(
                "{{PROFILE}}", self.state["profile_summary"][:3000]
            )
        if self.state.get("requested_route") == "web":
            prompt += "用户明确要求联网，必须先调用 web_search，不能用知识库代替联网。"
        elif self.state.get("kb_id") or self.state.get("kb_ids"):
            if not self.state.get("kb_searched"):
                prompt += "先调用 search_knowledge_base，用一到两个简短的教材术语查询，保留题目中的技术对象。"
            prompt += "阅读资料后调用 submit_answer 提交结果，资料不足也通过该工具提交。"
            prompt += "问题提到章节时，各个检索词都带上该章节名。需要补查时按缺失的定义、原因或方法换检索词。"
            prompt += "逐项回答学生的问题。说明方法时只使用资料中出现的接口名和命令。每条结论引用直接支撑它的原文。"
            if self.state.get("response_mode", "fast") == "fast":
                prompt += "用短段落给出所问结论和必要推理。一个来源足够时只引用该来源。仅在要求代码或例子时展开。"
        if self.state.get("minor"):
            prompt += minor_system_guard()
        return prompt

    def answer_quotes(self):
        rejected = set(self.state.get("qa_rejected_quote_ids") or [])
        return {e["chunk_id"]: e["matched_quote"] for e in self.evidence.registered()
                if e["chunk_id"] not in rejected and e.get("matched_quote")
                and e["matched_quote"] in " ".join(e["text"].split())}

    async def submit_quoted(self, args):
        quotes = self.answer_quotes()
        ids = list(dict.fromkeys(args["source_ids"]))
        if not quotes or any(i not in quotes for i in ids) or len(ids) > 2:
            return {"accepted": False, "errors": ["请使用本次已核对的教材原句"]}
        self.state["qa_quotes_checked"] = True
        if not ids:
            return {"accepted": True, "continue": True}
        answer = "\n\n".join(f"{quotes[i]} [来源 {n}]" for n, i in enumerate(ids, 1))
        return await self.submit({"answer": answer, "source_ids": ids})

    async def _source_excerpts(self, sources):
        """On synthesis failure, show relevant verbatim excerpts with real IDs."""
        passages = {item["chunk_id"]: item["text"] for item in sources}
        if not passages:
            return "", []
        chunk_ids = {"type": "string", "enum": list(passages)}
        fields = {"chunk_id": chunk_ids, "excerpt": {**TEXT, "minLength": 12, "maxLength": 750}}
        excerpt_schema = schema("excerpt", "", fields, ("chunk_id", "excerpt"))["parameters"]
        try:
            selected = await self.review(
                "qa_source_excerpts",
                "为问题中的各项需求挑选最相关的教材原文。逐字摘录，保留代码，勿改写或添加结论。"
                "仅输出 excerpts，最多三项。没有相关资料时用空列表。",
                {"question": self.state.get("query", ""), "passages": passages},
                max_tokens=1300,
                response_schema=schema("source_excerpts", "", {
                    "excerpts": {"type": "array", "maxItems": 3, "items": excerpt_schema},
                }, ("excerpts",))["parameters"],
            )
        except BudgetExceeded:
            raise
        except Exception:
            return "", []
        items = (selected or {}).get("excerpts")
        if not isinstance(items, list):
            return "", []
        ids, quoted = [], []
        for item in items[:3]:
            if not isinstance(item, dict) or not isinstance(item.get("chunk_id"), str):
                continue
            source = item["chunk_id"]
            quote = item.get("excerpt")
            if not isinstance(quote, str) or not 12 <= len(quote) <= 750 or quote not in passages.get(source, ""):
                continue
            if source not in ids:
                ids.append(source)
            quoted.append(f"{quote} [{ids.index(source) + 1}]")
        return ("教材相关原文\n\n" + "\n\n".join(quoted), ids) if ids else ("", [])

    async def submit(self, args):
        self._submissions += 1
        answer = str(args.get("answer") or "").strip()
        if not answer:
            return {"accepted": False, "errors": ["回答不能为空"]}
        try:
            evidence = await self.current_evidence()
        except Exception as exc:
            self.trace(type="source_validation", status="failed", error=type(exc).__name__)
            return {"accepted": False, "errors": ["资料有效性核验暂不可用，请重试"]}
        web = self.state.get("web_results") or []
        available = {item["chunk_id"] for item in evidence} | {item["url"] for item in web}
        ids = list(dict.fromkeys(args.get("source_ids") or []))
        if any(value not in available for value in ids):
            return {"accepted": False, "errors": ["来源必须来自本任务检索结果"]}
        explicit_web = self.state.get("requested_route") == "web"
        bound = bool(self.state.get("kb_id") or self.state.get("kb_ids"))
        if explicit_web and not self.state.get("web_queries"):
            return {"accepted": False, "errors": ["请先实际调用网页搜索"]}
        if bound and not evidence and not web:
            if "search_knowledge_base" not in self.handlers or self.state.get("kb_searched"):
                answer = NO_EVIDENCE_ANSWER
                self.state.update(refused=True, refusal_reason="no_evidence")
            else:
                attempts = list(self.state.get("_retrieval_queries", {}).get("kb", {}).values())
                exhausted = (self.state.get("_retrieval_budget", {}).get("kb", 0) >= self.deps.settings.retrieval_max_queries_per_turn
                             or attempts and all(q["attempts"] >= self.deps.settings.retrieval_query_max_attempts for q in attempts))
                if args.get("insufficient_evidence") and attempts and exhausted:
                    answer = "资料检索暂不可用，请稍后重试。"
                    self.state.update(refused=True, refusal_reason="retrieval_unavailable")
                else:
                    return {"accepted": False, "errors": ["请先检索授权知识库，失败时在剩余预算内重试"]}
        if explicit_web and not web:
            answer = WEB_NO_RESULTS_ANSWER
            self.state.update(refused=True, refusal_reason="no_web_results")
        if args.get("insufficient_evidence") and not self.state["refused"]:
            if not self.state.get("kb_searched") and not self.state.get("web_queries"):
                return {"accepted": False, "errors": ["请先实际检索资料并检查相关性"]}
            answer = "已检索的资料不足以回答这个问题。请补充相关章节，或缩小问题范围。"
            self.state.update(refused=True, refusal_reason="insufficient_evidence")
        cited_quotes = []
        if not self.state["refused"] and ids and not web and "submit_quoted_answer" in self.handlers:
            # A local model can cite the right passage yet reverse a causal or temporal relation.
            # Keep the exact evidence it selected in the fast, extractive answer.
            quotes = self.answer_quotes()
            cited_quotes = [i for i in ids if i in quotes]
            if cited_quotes:
                ids = cited_quotes
                answer = "\n\n".join(f"{quotes[i]} [来源 {n}]" for n, i in enumerate(ids, 1))
        if available and not ids and not self.state["refused"]:
            return {"accepted": False, "errors": ["请附上实际引用的来源 id"]}
        render_citation_footer = False
        if available and not self.state["refused"]:
            for index, source in enumerate(ids, 1):
                answer = answer.replace(f"[{source}]", f"[来源 {index}]")
            # Invalid inline numbering says nothing about whether the selected
            # source set supports the answer. Verify the text against that set,
            # then show the checked citations together if needed.
            markers = citation_markers(answer)
            labels = {int(m["label"]) for m in markers}
            if markers:
                content = replace_citations(answer, markers, dict.fromkeys(labels, "")).strip()
                if not content:
                    return {"accepted": False, "errors": ["回答不能为空"]}
                if len(ids) == 1 and labels != {1}:
                    answer = content
                    render_citation_footer = True
            by_id = {
                item["chunk_id"]: {"text": item["text"], "heading_path": item["heading_path"]}
                for item in evidence
            }
            by_id.update({
                item["url"]: {"text": item["content"], "heading_path": item["title"]}
                for item in web
            })
            # Preserve the order of [来源 N] in the submitted answer.
            sources = self.evidence.context_sources([by_id[source_id] for source_id in ids])
            source_text = "\n".join(item["text"] for item in sources)
            unsupported_names = [
                name for name in dict.fromkeys(_TECHNICAL_IDENTIFIER.findall(answer))
                if name not in source_text
            ]
            if cited_quotes:
                # Exact source matching proves attribution. Ask the reviewer the remaining
                # question directly: which excerpt, by itself, actually answers the learner?
                try:
                    choice = await self.review(
                        "qa_verify_quote_relevance",
                        "你是开卷问答的独立审阅人。原句均已核对出处。选择最能直接回答读者原问题的一个编号；"
                        "解释题需给出对应机制，只有相同主题或必须另外补充事实才能作答时填 0。只输出 index。",
                        {"question": self.state.get("query", ""), "excerpts": [
                            {"index": n, "text": quotes[i]} for n, i in enumerate(cited_quotes, 1)
                        ]},
                        response_schema=schema("quote_choice", "", {
                            "index": {"type": "integer", "enum": list(range(len(cited_quotes) + 1))}
                        }, ("index",))["parameters"],
                    )
                except BudgetExceeded:
                    raise
                except Exception:
                    choice = None
                index = (choice or {}).get("index")
                if type(index) is int and 1 <= index <= len(cited_quotes):
                    ids = [cited_quotes[index - 1]]
                    answer = f"{quotes[ids[0]]} [来源 1]"
                    checked = {"supported": True}
                elif type(index) is int and index == 0:
                    checked = {"supported": False, "unsupported_claims": [quotes[i] for i in cited_quotes]}
                else:
                    checked = None
            elif unsupported_names:
                checked = {
                    "supported": False,
                    "unsupported_claims": [
                        "所选原文未出现这些接口或命令，请删除或选择包含它们的原文："
                        + "、".join(unsupported_names[:6])
                    ],
                }
            elif len(ids) > 1:
                reviewed = self.evidence.context_sources([by_id[i] for i in ids])
                checked, answer, bound_ids = await review_citations(
                    self.review, self.state.get("query", ""), answer, dict(zip(ids, reviewed, strict=True)),
                )
                if bound_ids:
                    ids = bound_ids
                    render_citation_footer = False
            else:
                try:
                    checked = await self.review(
                        "qa_verify_support",
                        load_review_prompt("qa") + "只检查输入中 answer 字段的实际表述。"
                        "unsupported_claims 必须逐字摘自 answer，严禁摘抄 sources。"
                        "回答必须用原文直接解答 question。罗列主题相关的事实却没有解释问题的原因也应判 supported=false。"
                        "只认可给定原文能够支持的事实。现有 JSON 输出只需填写 unsupported_claims 和 supported。",
                        {"question": self.state.get("query", ""), "answer": answer, "sources": sources},
                        response_schema=schema("support_review", "", {
                            "supported": {"type": "boolean"}, "unsupported_claims": STRINGS,
                        }, ("supported", "unsupported_claims"))["parameters"],
                    )
                except BudgetExceeded:
                    raise
                except Exception:
                    checked = None
            if checked and (checked.get("supported") is False or checked.get("unsupported_claims")):
                if cited_quotes:
                    claims = [_CITATION_MARKER.sub("", str(v)).strip() for v in checked.get("unsupported_claims") or []]
                    rejected = [i for i in cited_quotes if any(claim and claim in quotes[i] for claim in claims)]
                    self.state.setdefault("qa_rejected_quote_ids", []).extend(rejected or cited_quotes)
                    self.state["qa_quotes_checked"] = not bool(self.answer_quotes())
                if self._submissions < 3:
                    self._verification_errors = checked.get("unsupported_claims") or ["回答缺少来源支撑"]
                    return {
                        "accepted": False,
                        "errors": self._verification_errors,
                    }
                excerpts, excerpt_ids = ("", [])
                if self.state.get("qa_section_loaded"):
                    excerpts, excerpt_ids = await self._source_excerpts(evidence[:20])
                if excerpt_ids:
                    answer, ids = excerpts, excerpt_ids
                    render_citation_footer = False
                else:
                    answer = "当前资料无法支持这个回答。请补充相关章节，或缩小问题范围。"
                    self.state.update(refused=True, refusal_reason="unsupported_answer")
            elif not checked or checked.get("supported") is not True:
                answer = "回答依据暂未完成核验，请稍后重试。"
                self.state.update(refused=True, refusal_reason="verification_unavailable")
        if self.state["refused"]:
            ids = []
        elif ids:
            # The chat renderer links [N] to the selected source at position N.
            markers = citation_markers(answer)
            labels = {int(m["label"]) for m in markers}
            answer = replace_citations(answer, markers, {label: f"[{label}]" for label in labels})
            if render_citation_footer:
                answer += "\n\n" + " ".join(f"[{index}]" for index in range(1, len(ids) + 1))
        if ids:
            chosen = [item for item in evidence if item["chunk_id"] in ids]
            try:
                current = await self.validated_evidence(chosen)
            except Exception as exc:
                self.trace(type="source_validation", status="failed", error=type(exc).__name__)
                return {"accepted": False, "errors": ["引用资料有效性核验暂不可用"]}
            if {item["chunk_id"] for item in current} != {item["chunk_id"] for item in chosen}:
                return {"accepted": False, "errors": ["引用资料已失效，请重新检索"]}
        by_id = {item["chunk_id"]: item for item in evidence}
        self.state["cited_evidences"] = [by_id[cid] for cid in ids if cid in by_id]
        self.state.update(
            answer=answer,
            source_ids=ids,
            route="web" if web or explicit_web else "kb" if evidence or bound else "direct",
            followups=list(
                dict.fromkeys(v.strip()[:120] for v in (args.get("followups") or []) if v.strip())
            )[:3] if not self.state["refused"] else [],
        )
        self.record.status = "completed"
        self.trace(type="generate", path=self.state["route"], regen=False)
        self.emit({"kind": "token", "text": answer, "attempt": 0})
        return {"accepted": True, "status": "completed"}
