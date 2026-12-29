"""Keep one verified RSS avatar thumbnail per platform and account."""

import sqlalchemy as sa
from alembic import op

revision = "f61c5ea109be"
down_revision = "c7d6a584bf12"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.create_table(
        "rss_avatar_cache",
        sa.Column("account_id", sa.String(255), nullable=False),
        sa.Column("platform", sa.String(255), nullable=False),
        sa.Column("source_url", sa.String(512), nullable=False),
        sa.Column("thumbnail", sa.LargeBinary(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "platform"),
    )


def downgrade(name: str = "") -> None:
    if not name:
        op.drop_table("rss_avatar_cache")
