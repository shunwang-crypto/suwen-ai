"""Pure insight matching; transactional admission is tested against PostgreSQL.

Head lifetime, source-event idempotency and classified capacity tests live in
integration/test_memory_lifecycle.py, rather than fake SQL-call counters.
"""

from eduagents_api.services import (
    INSIGHT_TEXT_MAX,
    INSIGHTS_KEEP_PER_USER,
    match_misconception_insights,
)
from eduagents_worker.reflection import match_insight_rows, match_insights

VOCAB = [
    ("kc-1", "导数定义", ["导数的定义"]),
    ("kc-2", "极值判定", ["极值"]),
    ("kc-3", "泰勒公式", []),
]

def test_match_insight_rows_keeps_student_evidence():
    rows = match_insight_rows(
        [
            {"kc_name": "导数定义", "signal": "confused", "evidence": " 为什么不能直接代入? "},
            {"kc_name": "极值", "signal": "understood", "evidence": "我会判定了"},  # alias
            {"kc_name": "量子纠缠", "signal": "confused", "evidence": "词表外丢弃"},
            {"kc_name": "泰勒公式", "signal": "confused", "evidence": "  "},  # 无原话丢弃
        ],
        VOCAB,
    )
    assert rows == [
        {"kc_id": "kc-1", "kc_name": "导数定义", "kind": "confused", "text": "为什么不能直接代入?"},
        {"kc_id": "kc-2", "kc_name": "极值判定", "kind": "understood", "text": "我会判定了"},
    ]

def test_match_insights_view_stays_consistent_with_rows():
    # 旧三元组接口是 match_insight_rows 的视图: 两者对同输入必须同判
    insights = [
        {"kc_name": "导数的定义", "signal": "confused", "evidence": "第一次"},
        {"kc_name": "导数定义", "signal": "understood", "evidence": "第二次"},  # 同 KC 先出现者胜
        {"kc_name": "泰勒公式", "signal": "understood", "evidence": "能自己展开了"},
    ]
    confused, understood, names = match_insights(insights, VOCAB)
    rows = match_insight_rows(insights, VOCAB)
    assert confused == ["kc-1"] and understood == ["kc-3"]
    assert names == {"kc-1": "导数定义", "kc-3": "泰勒公式"}
    assert [(r["kc_id"], r["kind"]) for r in rows] == [
        ("kc-1", "confused"),
        ("kc-3", "understood"),
    ]

def test_misconception_matching_and_per_text_attribution():
    texts = [
        "把导数定义当成了普通代入求值",
        "极值 判定时忘了检查二阶条件",  # alias + 归一化 (去空白)
        "完全词表外的误解",
    ]
    matched, name_by_id, kc_by_text = match_misconception_insights(texts, VOCAB)
    assert matched == ["kc-1", "kc-2"]  # 词表序, 去重 (旧 BKT 口径)
    assert name_by_id == {"kc-1": "导数定义", "kc-2": "极值判定"}
    assert kc_by_text == ["kc-1", "kc-2", None]

def test_misconception_one_text_multiple_kcs_first_in_vocab_order_wins():
    matched, _names, kc_by_text = match_misconception_insights(
        ["导数定义和泰勒公式一起混着错"], VOCAB
    )
    assert matched == ["kc-1", "kc-3"]  # BKT 两个都计
    assert kc_by_text == ["kc-1"]

def test_retention_constants():
    # 上限口径: 文本 ≤600 字 / 每用户最近 100 条 (brief-5 §4 P2-1)
    assert INSIGHT_TEXT_MAX == 600
    assert INSIGHTS_KEEP_PER_USER == 100
