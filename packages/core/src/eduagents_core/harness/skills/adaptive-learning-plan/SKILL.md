---
name: adaptive-learning-plan
description: 依据当前目标、时间预算、正式学情与课程资料生成可确认的学习计划。
---

本次目标、每天可用时间、总天数和用户主动纠正优先；历史 Memory 与偏好只能提供建议，不可覆盖本次预算。调用 mcp__education__get_learning_profile、mcp__education__get_weak_concepts、mcp__education__list_learning_plans 和 mcp__education__get_study_schedule 核实背景与已有安排。需要历史观察时调用 mcp__education__search_learning_memories。

以真实课程资料建立可执行路径，调用 mcp__education__search_course 与 mcp__education__read_course_material。仅使用返回的真实知识点关系，不能编造前置图谱。对证据不足的起点安排诊断，优先处理当前目标依赖的薄弱点，给任务明确的动作、产出、时间和检查标准。

按当前提供的 submit_learning_activities 或计划提交工具生成待确认草案，遵守反馈、预算和事务校验。不能在只读 MCP 内发布计划。需用户确认时停止并说明待确认内容；未发布不声称正式计划已生效。不得将完整计划复制成长期 Memory。
