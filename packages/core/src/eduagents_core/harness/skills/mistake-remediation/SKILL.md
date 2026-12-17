---
name: mistake-remediation
description: 使用真实错题、掌握证据和教材进行错误诊断与补救。
---

调用 mcp__education__get_recent_mistakes、mcp__education__get_assessment_results、mcp__education__get_weak_concepts 了解近期错误和正式证据；先确认课程与时间范围。没有数据就说明样本不足，不造演示错题。

区分概念混淆、前置知识缺失、计算错误、条件遗漏和读题误差，诊断要引用实际作答或评分数据。通过 mcp__education__search_course 和 mcp__education__read_course_material 验证解释。历史 Memory 只能补充背景，不替代评分或当前学习证据。

解释一处关键错误，给出最小纠正步骤，再设计一项变式练习。若需要后续计划，可加载 adaptive-learning-plan，用真实安排确定优先级；正式发布仍由现有任务提交与用户确认完成。未实际执行评分、发布或修改，不得宣称已经完成。
