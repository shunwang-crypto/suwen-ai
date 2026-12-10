"""Bind a synthesized answer's citation labels to the passages that support it."""

import re

from ..gateway.base import BudgetExceeded
from .prompts import load_review_prompt
from .toolkit import STRINGS, schema

# Match protected Markdown spans first so a formula, link or code index stays intact.
_INLINE = re.compile(
    r"(?P<ticks>`+).*?(?P=ticks)|(?P<math>\${1,2}).*?(?P=math)|"
    r"\[[^\]\n]*\]\([^\n)]*\)|\\\[.*?\\\]|"
    r"(?<!\\)\[\s*(?:来源\s*)?(?P<label>[0-9]{1,3})\s*\]", re.DOTALL,
)


def citation_markers(answer):
    return [m for m in _INLINE.finditer(answer) if m["label"] is not None]


def replace_citations(answer, markers, labels):
    for marker in reversed(markers):
        answer = answer[:marker.start()] + labels[int(marker["label"])] + answer[marker.end():]
    return answer


async def review_citations(review, question, answer, passages):
    """Use verbatim evidence to resolve labels independently of the author's numbering."""
    markers = citation_markers(answer)
    labels = list(dict.fromkeys(int(m["label"]) for m in markers)) or [0]
    binding = schema("citation", "", {
        "label": {"type": "integer", "enum": labels}, "quotes": STRINGS,
    }, ("label", "quotes"))["parameters"]
    try:
        checked = await review(
            "qa_verify_citations",
            load_review_prompt("qa") +
            "核对 answer 是否用给定资料准确回答 question。正文的标号是待核实的标签，不代表资料顺序。"
            "为每个标签抄录足以支持该处结论的连续原文，按原文逐字复制到 quotes，可选多个来源。"
            "选最短的充分引文，保留原有标点和 Markdown。若标签为 0，核实整段回答。忽略只有主题相关的段落。"
            "只输出 JSON 对象，字段为 citations、unsupported_claims、supported。"
            '格式为 {"citations":[{"label":1,"quotes":["连续原文"]}],"unsupported_claims":[],"supported":true}。'
            "label 必须取自输入 labels。缺少依据或答非所问时填 supported=false 并给出 unsupported_claims。",
            {"question": question, "answer": answer, "labels": labels, "sources": list(passages.values())},
            max_tokens=1300, response_schema=schema("citation_review", "", {
                "citations": {"type": "array", "items": binding, "maxItems": len(labels)},
                "unsupported_claims": STRINGS, "supported": {"type": "boolean"},
            }, ("citations", "unsupported_claims", "supported"))["parameters"],
        )
    except BudgetExceeded:
        raise
    except Exception:
        checked = None
    if not checked or checked.get("supported") is not True or checked.get("unsupported_claims"):
        return checked, answer, []
    texts = {key: " ".join(source["text"].split()) for key, source in passages.items()}
    resolved = {}
    bindings = checked.get("citations")
    for item in bindings if isinstance(bindings, list) else []:
        if not isinstance(item, dict) or type(item.get("label")) is not int:
            continue
        label = item["label"]
        if label not in labels or not isinstance(item.get("quotes"), list):
            continue
        for raw in item["quotes"]:
            quote = " ".join(raw.split()) if isinstance(raw, str) else ""
            matches = [key for key, text in texts.items() if quote and quote in text]
            if not matches and quote.startswith("$$"):
                # A quoted row can be wrapped as a standalone display formula.
                # Check the unchanged expression inside the wrapper.
                expression = quote.removeprefix("$$").removesuffix("$$").strip().removesuffix(r"\\").rstrip()
                if "=" in expression or "\\" in expression:
                    matches = [key for key, text in texts.items() if expression in text]
            if not matches:
                return {"supported": False, "unsupported_claims": ["引文无法在所选资料中定位"]}, answer, []
            resolved.setdefault(label, []).append(matches[0])
    if resolved.keys() != set(labels):
        return {"supported": False, "unsupported_claims": ["每个引用标号都需要可核实的原文"]}, answer, []
    ids = list(dict.fromkeys(source for label in labels for source in resolved[label]))
    replacements = {label: " ".join(f"[{ids.index(source) + 1}]" for source in dict.fromkeys(resolved[label]))
                    for label in labels}
    if markers:
        answer = replace_citations(answer, markers, replacements)
    else:
        answer = answer.rstrip() + "\n\n" + replacements[0]
    return checked, answer, ids
