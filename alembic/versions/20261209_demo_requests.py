"""Store incoming demo requests."""

from alembic import op
import sqlalchemy as sa

revision = "20261209_demo_requests"
down_revision = "20261023_unique_evaluation_per_session"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "demo_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("work_email", sa.String(150), nullable=False),
        sa.Column("company", sa.String(150), nullable=False),
        sa.Column("monthly_volume", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("demo_requests")
