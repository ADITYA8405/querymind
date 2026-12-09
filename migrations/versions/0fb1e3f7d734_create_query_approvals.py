"""create query approvals

Revision ID: 0fb1e3f7d734
Revises: 6c32941b52bc
Create Date: 2026-12-06 10:00:00.000000

QueryMind's internal approval records, in their own schema (querymind_internal)
so they are never part of the analytics schema that generated SQL may read.
No privileges are granted on the schema: the read-only query role cannot use it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '0fb1e3f7d734'
down_revision: Union[str, Sequence[str], None] = '6c32941b52bc'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "querymind_internal"


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(sa.schema.CreateSchema(SCHEMA))
    # New schemas grant nothing to PUBLIC; stated explicitly all the same.
    op.execute(f"REVOKE ALL ON SCHEMA {SCHEMA} FROM PUBLIC")
    op.create_table(
        "query_approvals",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("sql", sa.Text(), nullable=False),
        sa.Column("row_limit", sa.Integer(), nullable=False),
        sa.Column("tables", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("limit_adjusted", sa.Boolean(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("row_limit BETWEEN 1 AND 10000", name=op.f("ck_query_approvals_row_limit_range")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_query_approvals_expires_after_created")),
        sa.CheckConstraint(
            "status IN ('pending', 'executing', 'succeeded', 'failed')",
            name=op.f("ck_query_approvals_status_valid"),
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (consumed_at IS NULL)",
            name=op.f("ck_query_approvals_consumed_iff_not_pending"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_query_approvals")),
        sa.UniqueConstraint("nonce", name=op.f("uq_query_approvals_nonce")),
        schema=SCHEMA,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("query_approvals", schema=SCHEMA)
    op.execute(sa.schema.DropSchema(SCHEMA))
