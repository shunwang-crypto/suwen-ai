import json

import pytest

from eval.course_answer_checks import answer_checks, grade_course_answer
from eval.run_course_rag import GOLDEN

CASES = {case["id"]: case for case in map(json.loads, GOLDEN.read_text().splitlines())}


@pytest.mark.parametrize(("answer", "passed"), [
    ("IoU 是交集面积除以并集面积。完全重合时为 **1**，没有交集时为 **0**。", True),
    ("两个框完全相同和互不相交，IoU 分别为 1.0 和 0.0。", True),
    ("IoU=1 表示完全一致；IoU=0 表示互不重叠。", True),
    ("交并比取值在 0 到 1 之间：0 表示两个边界框无重合像素，1 表示两个边界框完全重合。", True),
    ("完全重合时，交集和并集面积相同，比值为 1。没有交集时，比值为 0。", True),
    ("当两框没有交集时，交集面积为 0，因此交并比为 0。完全重合时，它们的交并比为 1。", True),
    ("交集除以并集。完全重合时为 0，没有交集时为 1。", False),
    ("完全重合和互不相交，分别为 0 和 1。", False),
    ("交并比取值在 0 到 1 之间：0 表示两个边界框完全重合，1 表示两个边界框无重合像素。", False),
    ("完全重合时交并比为 1，但交并比为 0。没有交集时为 0。", False),
    ("完全重合、没有交集都是例子。交并比的范围是 0 到 1。", False),
])
def test_iou_conditions_must_match_the_reported_value(answer, passed):
    assert all(answer_checks(CASES["dl13"], answer).values()) is passed


@pytest.mark.parametrize(("answer", "passed"), [
    ("GPU 异步执行。CPU 只负责提交运算，GPU 此时尚未完成。先同步，等待完成后再读取结束时钟。", True),
    ("前端非阻塞，提交后立即返回。应在结束计时前调用 torch.cuda.synchronize()。", True),
    ("提交是异步的，CPU 立即返回，但两次读时钟之间无需等待 GPU。", False),
    ("先同步，再记录时钟。GPU 的浮点计算并不精确。", False),
])
def test_gpu_regression_checks_explanation_and_a_synchronized_measurement(answer, passed):
    assert CASES["dl12"]["live"] is True
    assert all(answer_checks(CASES["dl12"], answer).values()) is passed


def test_correct_citation_does_not_pass_an_answer_with_swapped_values():
    swaps = grade_course_answer(
        CASES["dl13"], "交并比等于交集面积除以并集面积。完全重合时为0，没有交集时为1。",
        section_match=True, refused=False, refusal_reason=None,
    )
    assert swaps["term_match"] and swaps["section_match"] and not swaps["passed"]
