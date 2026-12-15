"""Unmapped metadata needed to replay the frozen 0001 migration.

The current database drops organizations in 0052. This table has no ORM model
or business interface; retaining its original definition lets new installations
replay 0001 without rewriting the released migration.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


def register_initial_history(metadata):
    sa.Table(
        "organizations", metadata,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        info={"migration_only": True},
    )
    # Append after mapper construction: this column belongs to historical DDL,
    # not User's mapped attributes or current SELECT/INSERT statements.
    column = sa.Column("org_id", UUID(as_uuid=True),
                       sa.ForeignKey("organizations.id", name="users_org_id_fkey"),
                       info={"migration_only": True})
    metadata.tables["users"].append_column(column)
    for foreign_key in column.foreign_keys:
        foreign_key.constraint.info["migration_only"] = True
