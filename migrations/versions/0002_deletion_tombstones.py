"""Retain durable intent for late S3 uploads.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "deleted_objects",
        sa.Column("storage_key", sa.String(255), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_deleted_objects_last_checked_at", "deleted_objects", ["last_checked_at"])


def downgrade():
    op.drop_table("deleted_objects")
