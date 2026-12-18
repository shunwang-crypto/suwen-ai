"""Exact source-aware policy over the official native tool registry."""
import copy
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

SKILL_NAMES = frozenset({"course-grounded-qa", "socratic-tutor", "mistake-remediation",
                         "adaptive-learning-plan", "diagnostic-assessment", "learning-report"})
MCP_PREFIX = "mcp__education__"
_tool_feedback = ContextVar("suwen_tool_feedback", default=None)


@contextmanager
def capture_tool_feedback(handler):
    """Collect trusted business deltas for one native execution, never auth."""
    delta = {}
    token = _tool_feedback.set((handler, delta))
    try:
        yield delta
    finally:
        _tool_feedback.reset(token)


def emit_tool_event(emit, event, *, handler):
    capture = _tool_feedback.get()
    if capture is None or capture[0] is not handler:
        emit(event)
    elif event.get("status") == "done":
        # The native pre/post hooks own the single visible tool lifecycle;
        # preserve evidence/debug deltas from its reused business handler.
        capture[1].update(copy.deepcopy(event.get("delta") or {}))


def source(name):
    return "MCP" if name.startswith(MCP_PREFIX) else "Native" if name == "skill" else "Host"


def skill_root():
    root = Path(__file__).parent / "skills"
    if root.is_symlink():
        raise RuntimeError("Untrusted educational skill root")
    for name in SKILL_NAMES:
        path = root / name / "SKILL.md"
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            raise RuntimeError("Untrusted or missing educational skill asset")
    return root


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def skill_digest():
    root = skill_root()
    return fingerprint({name: (root / name / "SKILL.md").read_text() for name in sorted(SKILL_NAMES)})


def permitted_schemas(native_tools, host_schemas, handlers, mcp_schemas, *, skills):
    host = {item["name"]: item for item in host_schemas if item["name"] in handlers
            and item["name"] != "skill" and not item["name"].startswith(MCP_PREFIX)}
    mcp = {MCP_PREFIX + item["name"]: item for item in mcp_schemas}
    result = []
    for native in native_tools:
        name = native["name"]
        if name in host:
            spec = host[name]
        elif name in mcp or (skills and name == "skill"):
            spec = {key: native[key] for key in ("name", "description", "parameters") if key in native}
        else:
            continue
        result.append({"type": "function", "function": spec})
    return tuple(result)
