"""Reuse embeddings for unchanged learner memories."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, REAL

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("learner_insights")}
    if "embedding_key" not in columns:
        op.add_column("learner_insights", sa.Column("embedding_key", sa.String(64)))
    if "embedding" not in columns:
        op.add_column("learner_insights", sa.Column("embedding", ARRAY(REAL)))


def downgrade():
    op.drop_column("learner_insights", "embedding")
    op.drop_column("learner_insights", "embedding_key")
