"""MCP views of existing educational handlers, with the same task-owned state."""
from .toolkit import schema

READ_OPERATIONS = {
    "list_courses": "列出当前授权范围内真实课程知识库。",
    "get_learning_profile": "读取当前用户的正式掌握证据，不推测学习能力。",
    "get_learning_preferences": "读取当前用户启用的学习偏好。",
    "get_recent_mistakes": "读取当前用户近期真实且已核验的错题。",
    "get_assessment_results": "读取当前用户真实测验作答和评分。",
    "get_weak_concepts": "读取当前范围内正式薄弱知识点证据。",
    "get_due_reviews": "读取当前用户到期的已核验复习任务。",
    "list_learning_plans": "列出当前用户正式学习计划。",
    "get_plan_progress": "读取当前用户指定正式计划及完成进度。",
    "list_pending_tasks": "读取当前用户待确认的业务任务，不执行确认。",
    "get_study_schedule": "读取当前用户正式计划中的学习安排。",
}


def read_schemas():
    return [schema(name, text, {
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        **({"plan_id": {"type": "string", "format": "uuid"}} if name == "get_plan_progress" else {}),
    }, ("plan_id",) if name == "get_plan_progress" else ()) for name, text in READ_OPERATIONS.items()]


def capabilities(tools):
    """No duplicate retrieval loop, evidence registry or memory implementation."""
    aliases = {"search_course": "search_knowledge_base", "read_course_material": "read_material",
               "search_learning_memories": "search_learning_memories"}
    schemas, handlers = [], {}
    originals = {item["name"]: item for item in tools.schemas}
    for public, host in aliases.items():
        if host in tools.handlers:
            schemas.append({**originals[host], "name": public})
            handlers[public] = tools.handlers[host]
    if tools.deps.learning_data is not None:
        for spec in read_schemas():
            name = spec["name"]

            async def read(args, operation=name):
                result = await tools.deps.learning_data.read(tools.state, operation, args)
                return result

            schemas.append(spec)
            handlers[name] = read
    return schemas, handlers
