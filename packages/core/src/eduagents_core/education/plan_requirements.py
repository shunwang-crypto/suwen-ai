"""Trace explicitly requested exercises and deliverables to scheduled actions."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .plan import _iter_days

_CASES = re.compile(
    r"(?:练到|分别(?:练习|测试|验证)|(?:练习|测试|验收)(?:必须|要|需)?(?:覆盖|包含|包括))"
    r"\s*[:：]?\s*([^。；;！!？?\n]{2,120})"
)
_INPUT_CASES = re.compile(r"输入(?:数据|参数)?(?:可能|可以|会)(?:为|是)?\s*([^。；;，,！!？?\n]{2,100})")
_DELIVERABLE = re.compile(
    r"(?:提交|交付|产出)\s*(?P<quantity>(?:一|1)[张份个段]\s*)?(?P<artifact>[^，,。；;\n]{2,80})"
)
_WRITTEN_CHECK = re.compile(r"(?:^|并(?:且)?)\s*(?:写出|写明)\s*([^，,。；;\n]{2,32})")
_END = re.compile(r"[,，]\s*(?:最后|最终|然后|接着|每天|并且)|并(?:写出|写明|提交|解释)")
_ITEMS = re.compile(r"、|[,，]|以及|还有|或者|或|和|与")
_ACTION = re.compile(
    r"测试|运行|验证|检验|查找|推演|计算|测量|写出|写明|解释|比较|判断|演示|"
    r"列出|提交|交付|制作|填(?:写|入)|记录|构造|输入|绘制|画出|说明|模拟|实现"
)
_OMIT = re.compile(r"跳过|略过|省略|无需|不必|不要求|不需要|不用|不要|不(?:测试|验证|练习|处理)")
_EMPTY_INPUT = frozenset(("空", "空输入", "空数组", "空列表", "空序列", "[]"))
_REPEATED = frozenset(("重复值", "重复元素", "重复项"))


@dataclass(frozen=True)
class Requirement:
    text: str
    phase: str


def _items(raw):
    for item in _ITEMS.split(_END.split(raw, maxsplit=1)[0]):
        item = re.sub(r"^(?:可能)?(?:含有|存在|为|有)\s*", "", item.strip(" \t“”\"'《》"))
        item = re.sub(r"(?:等(?:边界|情况|用例)?|[两三四五\d]种(?:情况|用例))$", "", item).strip()
        if item == "空":
            yield "空输入"
        elif 2 <= len(item) <= 24 and not re.match(r"(?:上述|这些|[一二两三四五六\d]+[个项种])", item):
            yield item


def requested_requirements(state) -> tuple[Requirement, ...]:
    """Keep named cases and concrete artifacts grounded in the student's own words."""
    requirements = {}
    for field in ("goal", "target_outcome", "success_criteria"):
        student_text = str(state.get(field) or "")
        for match in _CASES.finditer(student_text):
            if _OMIT.search(student_text[max(0, match.start() - 5):match.start()] + match[0][:2]):
                continue
            for item in _items(match[1]):
                requirements.setdefault(item, Requirement(item, "practice"))
        for match in _INPUT_CASES.finditer(student_text):
            cases = list(_items(match[1]))
            if len(cases) >= 2:
                for item in cases:
                    requirements.setdefault(item, Requirement(item, "practice"))
        for match in _DELIVERABLE.finditer(student_text):
            prefix = student_text[max(0, match.start() - 6):match.start()]
            if not match["quantity"] and not re.search(r"(?:最后|最终|验收时)(?:要|需|必须)?\s*$", prefix):
                continue
            item = re.split(r"并(?:说明|解释|写出)", match["artifact"], maxsplit=1)[0].rsplit("的", 1)[-1].strip()
            if 2 <= len(item) <= 24:
                requirements[item] = Requirement(item, "assessment")
        if field == "success_criteria":
            for match in _WRITTEN_CHECK.finditer(student_text):
                item = match[1].strip()
                requirements[item] = Requirement(item, "assessment")
    return tuple(requirements.values())


def _normalized(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def _terms(text):
    term = _normalized(text)
    if term in _EMPTY_INPUT:
        return (_EMPTY_INPUT - {"空"}) | {"输入为空", "长度为0"}
    if term in _REPEATED:
        return _REPEATED | {"重复数字", "相同元素", "相同值"}
    return (term,)


def requirement_coverage(plan, state):
    rows = []
    days = _iter_days(plan) if plan else ()
    for requirement in requested_requirements(state):
        phases = ("practice", "assessment") if requirement.phase == "practice" else ("assessment",)
        terms = _terms(requirement.text)
        tasks = []
        for day in days:
            for task in day["tasks"]:
                if task.get("learning_phase") not in phases:
                    continue
                # The compiler may copy criteria from the request. Give credit
                # only for instructions specifying a task the student can do.
                clauses = (
                    _normalized(clause)
                    for instruction in task.get("instructions") or ()
                    for clause in re.split(r"[。！？；;!\n]|[,，](?=\s*(?:但|无需|跳过|不用))", instruction)
                )
                if any(_ACTION.search(clause) and not _OMIT.search(clause)
                       and any(term in clause for term in terms) for clause in clauses):
                    tasks.append({"day": day["day"], "step_key": task["step_key"]})
        rows.append({"requirement": requirement.text, "phase": requirement.phase, "tasks": tasks})
    return rows
