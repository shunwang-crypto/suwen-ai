"""Answer checks for specific facts in the D2L course regression."""

import re
import unicodedata

_IOU_CONDITION = re.compile(
    r"(?P<identical>完全(?:重合|重叠|相同|一致)|一模一样|两个框相同)"
    r"|(?P<disjoint>不(?:相交|交叠|重叠)|无(?:交集|重叠|重合)|没有(?:交集|重叠|重合|相交)|交集为空)"
)
_NUMBER = r"(?<![\d.+-])(?:\d+(?:\.\d+)?|[一零])(?![\d.%])"
_BOUNDARY_VALUE = re.compile(_NUMBER)
_IOU_VALUE = re.compile(r"(?:IoU|交并比|比值)\s*[)}]?\s*(?:的值)?\s*(?:=|等于|为|是|取)\s*" + f"({_NUMBER})", re.I)
_VALUE_BEFORE_CONDITION = re.compile(f"({_NUMBER})" + r"\s*(?:表示|代表|对应)")


def _values(pattern, text):
    return [float({"一": "1", "零": "0"}.get(value, value)) for value in pattern.findall(text)]


def _iou_boundaries(text):
    values_by_condition = {"identical": set(), "disjoint": set()}
    for sentence in re.split(r"[。；;！!\n]", text):
        sentence = re.sub(r"^\s*(?:[-*]\s+|\d+(?:\.\s+|[)、]\s*))", "", sentence)
        conditions = [item.lastgroup for item in _IOU_CONDITION.finditer(sentence)]
        enum = re.search(r"(?:分别|依次)(.*)", sentence)
        values = _values(_BOUNDARY_VALUE, enum[1]) if enum else []
        if len(conditions) == len(values) == 2:
            for condition, value in zip(conditions, values, strict=True):
                values_by_condition[condition].add(value)
            continue
        context = None
        for clause in re.split(r"[,，]|而(?=[^，。；]{0,10}(?:交集|相交|重合|重叠))", sentence):
            conditions = list(_IOU_CONDITION.finditer(clause))
            if conditions:
                context = conditions[0].lastgroup if len(conditions) == 1 else None
            if context is None:
                continue
            values = _values(_IOU_VALUE, clause)
            if not values and len(conditions) == 1:
                values = _values(_VALUE_BEFORE_CONDITION, clause[:conditions[0].start()])
            if not values and (len(conditions) == 1 or re.match(r"\s*(?:则|所以|因此)?[为是=]", clause)):
                remainder = _IOU_CONDITION.sub(" ", clause)
                remainder = re.sub(r"一(?=[\u4e00-\u9fff])", "", remainder)
                if not re.search(r"面积|范围|不是|并非|不等于", remainder):
                    values = _values(_BOUNDARY_VALUE, remainder)
            if len(values) == 1:
                values_by_condition[context].add(values[0])
    return {
        "iou_identical_is_one": values_by_condition["identical"] == {1},
        "iou_disjoint_is_zero": values_by_condition["disjoint"] == {0},
    }


def _gpu_timing(text):
    async_execution = re.search(r"异步|非阻塞|后台执行|asynchronous", text, re.I)
    submission_precedes_completion = re.search(
        r"尚未完成|还未完成|还在[运行计算执行]+|仍在[运行计算执行]+|"
        r"仅.{0,18}(?:提交|入队|排队|启动)|只.{0,18}(?:提交|入队|排队|启动)|"
        r"提前返回|立即返回|(?:还|仍|可能)在后台|(?:不|无需)等待.{0,18}(?:完成|结束)|"
        r"计算.{0,8}(?:未完成|才开始)",
        text,
    )
    synchronize = re.search(
        r"同步|synchroni[sz]e|waitall|等待.{0,20}(?:完成|结束|执行完)|CUDA\s*Event",
        text,
        re.I,
    )
    wait_before_stop = re.search(
        r"(?:同步|synchroni[sz]e|waitall|完成|结束|执行完).{0,35}(?:后|再|然后).{0,16}"
        r"(?:读|取|测|记|停止|计算|计时|钟)|"
        r"(?:结束计时|读.{0,8}(?:结束时间|时钟)|记录.{0,5}(?:结束时间|终点)|停止计时)"
        r".{0,12}前.{0,24}(?:同步|等待|synchroni[sz]e|waitall)|"
        r"(?:计时|测量).{0,12}(?:前后|两端|起止).{0,16}(?:同步|等待)|"
        r"CUDA\s*Event.{0,70}(?:elapsed_time|事件间|时间差|在\s*GPU\s*上计时)",
        text,
        re.I,
    )
    return {
        "async_submission_precedes_execution_end": bool(async_execution and submission_precedes_completion),
        "synchronize_before_reading_elapsed_time": bool(synchronize and wait_before_stop),
    }


_CHECKS = {"iou-boundaries": _iou_boundaries, "gpu-timing": _gpu_timing}


def answer_checks(case, answer):
    name = case.get("answer_check")
    if not name:
        return {}
    text = unicodedata.normalize("NFKC", answer)
    text = re.sub(r"\[(?:来源|引用|Source)\s*[^\]]*\]", "", text, flags=re.I)
    text = text.translate(str.maketrans("", "", "*\x60$"))
    return _CHECKS[name](text)


def grade_course_answer(case, answer, *, section_match, refused, refusal_reason):
    terms = all(any(term in answer for term in group) for group in case.get("terms", []))
    contradictions = [claim for claim in case.get("contradictions", []) if claim in answer]
    checks = answer_checks(case, answer)
    correct = (
        not refused and section_match and terms and not contradictions and all(checks.values())
        if "chapter" in case
        else refused and refusal_reason in {"insufficient_evidence", "no_evidence", "unsupported_answer"}
    )
    return {
        "passed": bool(answer and correct), "section_match": section_match,
        "term_match": terms, "contradictions": contradictions, "answer_checks": checks,
    }
