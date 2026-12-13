"""GitLab Delivery Control Tower: deep MR/Pipeline/Environment sync and webhooks.

Revision ID: 0005
Revises: 0004
"""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("platform_connections", sa.Column("encrypted_webhook_secret", sa.Text(), nullable=True))
    op.add_column("platform_connections", sa.Column("last_webhook_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repositories", sa.Column("last_webhook_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("branches", sa.Column("pipeline_status", sa.String(32), nullable=True))
    op.add_column("branches", sa.Column("pipeline_url", sa.String(2048), nullable=True))
    op.add_column("branches", sa.Column("pipeline_oid", sa.String(128), nullable=True))
    op.add_column("branches", sa.Column("pipeline_updated_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("pull_requests", sa.Column("iid", sa.Integer(), nullable=True))
    op.add_column("pull_requests", sa.Column("draft", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("pull_requests", sa.Column("has_conflicts", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("pull_requests", sa.Column("detailed_merge_status", sa.String(64), nullable=True))
    op.add_column("pull_requests", sa.Column("blocking_discussions_resolved", sa.Boolean(), nullable=True))
    op.add_column("pull_requests", sa.Column("author_username", sa.String(255), nullable=True))
    op.add_column("pull_requests", sa.Column("reviewers", sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
    op.add_column("pull_requests", sa.Column("approved", sa.Boolean(), nullable=True))
    op.add_column("pull_requests", sa.Column("approvals_count", sa.Integer(), nullable=True))
    op.add_column("pull_requests", sa.Column("approvals_required", sa.Integer(), nullable=True))
    op.add_column("pull_requests", sa.Column("pipeline_status", sa.String(32), nullable=True))
    op.add_column("pull_requests", sa.Column("pipeline_url", sa.String(2048), nullable=True))
    op.create_index("ix_pull_requests_iid", "pull_requests", ["iid"])

    op.create_table(
        "gitlab_deployments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("environment_name", sa.String(255), nullable=False),
        sa.Column("environment_tier", sa.String(64), nullable=True),
        sa.Column("ref_name", sa.String(1024), nullable=False),
        sa.Column("is_tag", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("commit_oid", sa.String(128), nullable=False),
        sa.Column("deployed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("web_url", sa.String(2048), nullable=True),
        sa.Column("triggered_by", sa.String(255), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("repository_id", "external_id"),
    )
    op.create_index("ix_gitlab_deployments_repository_id", "gitlab_deployments", ["repository_id"])

    op.drop_table("release_sources")

    op.execute(
        sa.text(
            "UPDATE platform_connections "
            "SET auth_disabled = 1, last_error = :reason "
            "WHERE kind != 'gitlab'"
        ).bindparams(reason="不再支持非 GitLab 来源，请迁移或移除。")
    )


def downgrade():
    op.create_table(
        "release_sources",
        sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), primary_key=True),
        sa.Column("connection_id", sa.Integer(), sa.ForeignKey("platform_connections.id"), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(1024), nullable=False),
        sa.Column("records", sa.JSON(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.drop_index("ix_gitlab_deployments_repository_id", table_name="gitlab_deployments")
    op.drop_table("gitlab_deployments")

    op.drop_index("ix_pull_requests_iid", table_name="pull_requests")
    with op.batch_alter_table("pull_requests") as batch:
        for col in (
            "pipeline_url",
            "pipeline_status",
            "approvals_required",
            "approvals_count",
            "approved",
            "reviewers",
            "author_username",
            "blocking_discussions_resolved",
            "detailed_merge_status",
            "has_conflicts",
            "draft",
            "iid",
        ):
            batch.drop_column(col)

    with op.batch_alter_table("branches") as batch:
        for col in ("pipeline_updated_at", "pipeline_oid", "pipeline_url", "pipeline_status"):
            batch.drop_column(col)

    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("last_webhook_at")

    with op.batch_alter_table("platform_connections") as batch:
        batch.drop_column("last_webhook_at")
        batch.drop_column("encrypted_webhook_secret")
