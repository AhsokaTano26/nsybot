"""Persist per-instance X collector health and pending QQ operations reports."""

import sqlalchemy as sa
from alembic import op

revision = "f690a3d4b125"
down_revision = "e5f8b2c3d014"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.create_table(
        "rss_twitter_hub",
        sa.Column("hub_key", sa.String(64), nullable=False),
        sa.Column("disabled", sa.Boolean(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("retry_at", sa.DateTime(), nullable=True),
        sa.Column("reason", sa.String(96), nullable=False),
        sa.PrimaryKeyConstraint("hub_key", name=op.f("pk_rss_twitter_hub")),
        info={"bind_key": "rssget"},
    )
    op.create_table(
        "rss_twitter_hub_notice",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("body", sa.Text(), nullable=False),
        sqlite_autoincrement=True,
        info={"bind_key": "rssget"},
    )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table("rss_twitter_hub_notice")
    op.drop_table("rss_twitter_hub")
