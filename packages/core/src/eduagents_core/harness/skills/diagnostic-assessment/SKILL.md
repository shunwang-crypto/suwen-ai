---
name: diagnostic-assessment
description: 围绕真实薄弱点和课程证据生成有覆盖、难度梯度与有效评分标准的诊断测验。
---

用 mcp__education__get_weak_concepts、mcp__education__get_assessment_results 查看真实证据。确认测验目的、知识点、题量和授权教材范围，通过 mcp__education__search_course 和 mcp__education__read_course_material 核实内容。

按基础识别、应用与迁移设计难度梯度；每题检查条件、唯一答案或明确评分规则、干扰项合理性、解析与来源是否一致。没有数据时标记校准性质，不以模型推测授予掌握度。

实际有 submit_blueprint 时提交蓝图并等待规定确认，再通过 submit_quiz 提交题目。根据核验错误修正；只读 MCP 不能提交作答、评分或改写学情。普通聊天只展示建议，正式记录需走业务工具。
