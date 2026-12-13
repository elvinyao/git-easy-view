"""Record when a release plan locks its versions.

Only deployments at or after this moment confirm a release item automatically.

Revision ID: 0006
Revises: 0005
"""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("release_plans") as batch:
        batch.add_column(sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True))
    # Existing started plans: take the activation audit event, else the creation time.
    op.execute(
        sa.text(
            "UPDATE release_plans SET activated_at = COALESCE("
            " (SELECT MIN(created_at) FROM audit_events"
            "  WHERE action = 'release.activate' AND entity_type = 'ReleasePlan'"
            "  AND entity_id = release_plans.id),"
            " created_at)"
            " WHERE status != 'draft'"
        )
    )


def downgrade():
    with op.batch_alter_table("release_plans") as batch:
        batch.drop_column("activated_at")
