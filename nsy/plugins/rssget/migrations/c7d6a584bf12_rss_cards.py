"""Remember the bilingual display preference and optional feed avatar."""

import sqlalchemy as sa
from alembic import op

revision = "c7d6a584bf12"
down_revision = "f690a3d4b125"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.add_column("Group_config", sa.Column("include_original", sa.Boolean(), nullable=False, server_default="0"))
    op.add_column("rss_feed_cache", sa.Column("avatar_url", sa.String(512), nullable=True))


def downgrade(name: str = "") -> None:
    if name:
        return
    with op.batch_alter_table("rss_feed_cache") as batch:
        batch.drop_column("avatar_url")
    with op.batch_alter_table("Group_config") as batch:
        batch.drop_column("include_original")
