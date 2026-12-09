"""location extra fields.

Revision ID: 7b3e9a1c4d20
Revises: fe4970567bb3
Create Date: 2026-11-29 14:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "7b3e9a1c4d20"
down_revision = "fe4970567bb3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table holding extra field values of locations."""
    # Purely additive. Locations are not rows, so the location's name is the key.
    op.create_table(
        "location_field",
        sa.Column("location", sa.String(length=64), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("location", "key"),
    )
    op.create_index(op.f("ix_location_field_location"), "location_field", ["location"], unique=False)
    op.create_index(op.f("ix_location_field_key"), "location_field", ["key"], unique=False)


def downgrade() -> None:
    """Perform the downgrade."""
    op.drop_index(op.f("ix_location_field_key"), table_name="location_field")
    op.drop_index(op.f("ix_location_field_location"), table_name="location_field")
    op.drop_table("location_field")
