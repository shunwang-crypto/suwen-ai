"""Exact source-aware policy over the official native tool registry."""
import hashlib
import json
from pathlib import Path

SKILL_NAMES = frozenset({"course-grounded-qa", "socratic-tutor", "mistake-remediation",
                         "adaptive-learning-plan", "diagnostic-assessment", "learning-report"})
MCP_PREFIX = "mcp__education__"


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
