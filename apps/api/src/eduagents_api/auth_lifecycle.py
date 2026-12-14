"""Short authentication transactions, shared by rotation/reset/deletion."""

from sqlalchemy import text


async def lock_auth_user(session, user_id):
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                          {"key": f"auth:{user_id}"})
