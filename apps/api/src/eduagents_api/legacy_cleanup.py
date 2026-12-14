"""Privacy cleanup of classified old SQL rows; no retired runtime dependency."""

import uuid

from sqlalchemy import text

LEGACY_CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")


async def cleanup_legacy_checkpoints(session, user_id, *, session_id=None):
    user = str(uuid.UUID(str(user_id)))
    if session_id is not None:
        identity = str(uuid.UUID(str(session_id)))
        patterns = [(f"{kind}:{user}:{identity}:%", f"{kind}:{user}:{identity}") for kind in ("qa", "chat")]
    else:
        patterns = [(f"{kind}:{user}:%", "") for kind in ("chat", "qa", "quiz", "plan", "tutor")]
    counts = {}
    for table in LEGACY_CHECKPOINT_TABLES:
        exists = await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table}"})
        if exists is None:
            continue
        counts[table] = 0
        for prefix, exact in patterns:
            result = await session.execute(text(f"DELETE FROM {table} WHERE thread_id LIKE :prefix OR thread_id=:exact"),
                                           {"prefix": prefix, "exact": exact})
            counts[table] += result.rowcount
    return counts
