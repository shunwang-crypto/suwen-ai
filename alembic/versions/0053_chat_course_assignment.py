"""Persistent user-selected course folders, preserving historical source scopes."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    # 0001 builds its frozen table set from current ORM metadata. A fresh
    # replay can therefore already contain these fields; do not rewrite 0001.
    inspector = sa.inspect(op.get_bind())
    columns = {c["name"]: c for c in inspector.get_columns("chat_sessions")}
    if "course_id" not in columns:
        op.add_column("chat_sessions", sa.Column("course_id", UUID(as_uuid=True), nullable=True))
    elif not isinstance(columns["course_id"]["type"], UUID) or not columns["course_id"]["nullable"]:
        raise RuntimeError("CHAT_COURSE_SCHEMA_MISMATCH: course_id")
    if "course_assigned" not in columns:
        op.add_column("chat_sessions", sa.Column("course_assigned", sa.Boolean(), nullable=False, server_default=sa.false()))
    elif not isinstance(columns["course_assigned"]["type"], sa.Boolean) or columns["course_assigned"]["nullable"]:
        raise RuntimeError("CHAT_COURSE_SCHEMA_MISMATCH: course_assigned")
    keys = [key for key in inspector.get_foreign_keys("chat_sessions") if key["constrained_columns"] == ["course_id"]]
    if keys:
        if len(keys) != 1 or keys[0]["referred_table"] != "knowledge_bases" or keys[0]["referred_columns"] != ["id"] or keys[0]["options"].get("ondelete") != "SET NULL":
            raise RuntimeError("CHAT_COURSE_SCHEMA_MISMATCH: foreign key")
        if keys[0]["name"] != "fk_chat_sessions_course_id":
            quoted = op.get_bind().dialect.identifier_preparer.quote(keys[0]["name"])
            op.execute(f"ALTER TABLE chat_sessions RENAME CONSTRAINT {quoted} TO fk_chat_sessions_course_id")
    else:
        op.create_foreign_key("fk_chat_sessions_course_id", "chat_sessions", "knowledge_bases", ["course_id"], ["id"], ondelete="SET NULL")



def downgrade():
    op.drop_constraint("fk_chat_sessions_course_id", "chat_sessions", type_="foreignkey")
    op.drop_column("chat_sessions", "course_assigned")
    op.drop_column("chat_sessions", "course_id")
