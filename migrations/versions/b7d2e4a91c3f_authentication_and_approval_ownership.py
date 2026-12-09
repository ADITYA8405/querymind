"""Authentication and approval ownership.

Revision ID: b7d2e4a91c3f
Revises: 0fb1e3f7d734
Create Date: 2026-12-08

Adds, in querymind_internal (no privileges for PUBLIC; the runtime role's
grants come from scripts/app_role.sql, re-run after this migration):

* users          operator-provisioned accounts (Argon2id hashes only)
* user_sessions  server-side sessions (SHA-256 of the token only)
* login_throttle sign-in attempt counters (HMAC keys only)

and makes every approval belong to a user:

* DELETES every existing approval. They were issued before sign-in existed
  and have no owner; assigning them to anyone would hand out approvals that
  person never made. (Approvals live at most an hour; take a backup first if
  the history matters.) Then adds query_approvals.user_id NOT NULL,
  REFERENCES users ON DELETE RESTRICT.
* A BEFORE UPDATE trigger that, for every role, keeps approved fields and
  the owner immutable, never lets a consumed approval be reset, and only
  allows status pending -> executing -> succeeded | failed.

Runs as the owner role (migrations/env.py).

IRREVERSIBLE DATA LOSS -- back up the database (pg_dump) before either step:

* Upgrade permanently DELETES every existing row of
  querymind_internal.query_approvals (pending, used and finished alike).
  Downgrading does not bring them back; only a restore from a backup does.
* Downgrade permanently DELETES every user account (and its password hash),
  every session and every sign-in throttle counter (it drops the users,
  user_sessions and login_throttle tables), and removes approval ownership
  (it drops query_approvals.user_id, its foreign key and index), together
  with the guard trigger and its function. Approvals created after the
  upgrade remain, without an owner. Upgrading again recreates empty tables:
  accounts must be created again with python -m app.auth.manage, and the
  runtime grants re-applied with scripts/app_role.sql.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d2e4a91c3f"
down_revision: Union[str, Sequence[str], None] = "0fb1e3f7d734"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "querymind_internal"

EMAIL_CHECK = (
    "char_length(email) BETWEEN 3 AND 254 AND octet_length(email) = char_length(email) "
    "AND email = lower(email) AND email ~ '^[!-?A-~]+@[!-?A-~]+$'"
)

# Kept verbatim here (a migration must not change when application code
# does); tests check it matches app/models/internal.py.
GUARD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION querymind_internal.query_approvals_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
  IF ROW(NEW.id, NEW.user_id, NEW.nonce, NEW.sql, NEW.row_limit, NEW.tables, NEW.limit_adjusted,
         NEW.question, NEW.explanation, NEW.created_at, NEW.expires_at)
     IS DISTINCT FROM
     ROW(OLD.id, OLD.user_id, OLD.nonce, OLD.sql, OLD.row_limit, OLD.tables, OLD.limit_adjusted,
         OLD.question, OLD.explanation, OLD.created_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'query_approvals: approved fields are immutable' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.consumed_at IS NOT NULL AND NEW.consumed_at IS DISTINCT FROM OLD.consumed_at THEN
    RAISE EXCEPTION 'query_approvals: a consumed approval cannot be reset' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status = 'executing')
       OR (OLD.status = 'executing' AND NEW.status IN ('succeeded', 'failed'))) THEN
    RAISE EXCEPTION 'query_approvals: invalid status transition' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status IN ('succeeded', 'failed') AND ROW(NEW.error_code, NEW.row_count, NEW.finished_at)
       IS DISTINCT FROM ROW(OLD.error_code, OLD.row_count, OLD.finished_at) THEN
    RAISE EXCEPTION 'query_approvals: a finished approval cannot be changed' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$guard$
"""

GUARD_TRIGGER_SQL = (
    "CREATE TRIGGER query_approvals_guard BEFORE UPDATE ON querymind_internal.query_approvals "
    "FOR EACH ROW EXECUTE FUNCTION querymind_internal.query_approvals_guard()"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "users",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(EMAIL_CHECK, name=op.f("ck_users_email_normalised")),
        sa.CheckConstraint("password_hash LIKE '$argon2id$%'", name=op.f("ck_users_password_hash_argon2id")),
        sa.CheckConstraint("display_name IS NULL OR char_length(display_name) BETWEEN 1 AND 100",
                           name=op.f("ck_users_display_name_length")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
        schema=SCHEMA,
    )
    op.create_table(
        "user_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("octet_length(token_hash) = 32", name=op.f("ck_user_sessions_token_hash_sha256")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_user_sessions_expires_after_created")),
        sa.CheckConstraint("revoked_at IS NULL OR revoked_at >= created_at",
                           name=op.f("ck_user_sessions_revoked_after_created")),
        sa.ForeignKeyConstraint(["user_id"], [f"{SCHEMA}.users.id"], ondelete="CASCADE",
                                name=op.f("fk_user_sessions_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_sessions")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_user_sessions_token_hash")),
        schema=SCHEMA,
    )
    op.create_index("ix_user_sessions_active_user_id", "user_sessions", ["user_id"], schema=SCHEMA,
                    postgresql_where=sa.text("revoked_at IS NULL"))
    op.create_index("ix_user_sessions_expires_at", "user_sessions", ["expires_at"], schema=SCHEMA)
    op.create_table(
        "login_throttle",
        sa.Column("key_hash", sa.LargeBinary(), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.CheckConstraint("octet_length(key_hash) = 32", name=op.f("ck_login_throttle_key_hash_length")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_login_throttle_attempts_not_negative")),
        sa.PrimaryKeyConstraint("key_hash", name=op.f("pk_login_throttle")),
        schema=SCHEMA,
    )
    op.create_index("ix_login_throttle_window_start", "login_throttle", ["window_start"], schema=SCHEMA)
    for table in ("users", "user_sessions", "login_throttle"):
        op.execute(f"REVOKE ALL ON {SCHEMA}.{table} FROM PUBLIC")

    # Pre-authentication approvals have no owner: remove them (decision 5).
    op.execute(f"DELETE FROM {SCHEMA}.query_approvals")
    op.add_column("query_approvals", sa.Column("user_id", sa.UUID(), nullable=False), schema=SCHEMA)
    op.create_foreign_key(op.f("fk_query_approvals_user_id_users"), "query_approvals", "users",
                          ["user_id"], ["id"], source_schema=SCHEMA, referent_schema=SCHEMA, ondelete="RESTRICT")
    op.create_index("ix_query_approvals_user_id_created_at", "query_approvals", ["user_id", "created_at"],
                    schema=SCHEMA)

    op.execute(GUARD_FUNCTION_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {SCHEMA}.query_approvals_guard() FROM PUBLIC")
    op.execute(GUARD_TRIGGER_SQL)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(f"DROP TRIGGER query_approvals_guard ON {SCHEMA}.query_approvals")
    op.execute(f"DROP FUNCTION {SCHEMA}.query_approvals_guard()")
    op.drop_index("ix_query_approvals_user_id_created_at", table_name="query_approvals", schema=SCHEMA)
    op.drop_constraint(op.f("fk_query_approvals_user_id_users"), "query_approvals", schema=SCHEMA,
                       type_="foreignkey")
    op.drop_column("query_approvals", "user_id", schema=SCHEMA)
    op.drop_index("ix_login_throttle_window_start", table_name="login_throttle", schema=SCHEMA)
    op.drop_table("login_throttle", schema=SCHEMA)
    op.drop_index("ix_user_sessions_expires_at", table_name="user_sessions", schema=SCHEMA)
    op.drop_index("ix_user_sessions_active_user_id", table_name="user_sessions", schema=SCHEMA)
    op.drop_table("user_sessions", schema=SCHEMA)
    op.drop_table("users", schema=SCHEMA)
