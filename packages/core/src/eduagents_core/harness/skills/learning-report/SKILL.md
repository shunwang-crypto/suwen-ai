---
name: learning-report
description: 基于真实计划、作答、错题、复习与正式掌握证据生成学习报告。
---

读取 mcp__education__get_learning_profile、mcp__education__get_assessment_results、mcp__education__get_recent_mistakes、mcp__education__get_due_reviews、mcp__education__list_learning_plans 和 mcp__education__get_plan_progress 中与当前范围有关的数据。

报告区分有时间序列支持的变化和单次快照。列出观察范围、已完成与未完成任务、错题分布、证据不足之处；没有可比历史数据时不宣称掌握度提升、效率改善或趋势。Memory 是历史观察，不能替代 BKT/FSRS 业务证据。

给出少量可执行的复习和下一步建议，与当前时间预算、已有安排一致。需要计划时加载 adaptive-learning-plan 并沿现有确认机制提交；不增加后台写入。所有引用、权限和来源版本继续由宿主核验。
