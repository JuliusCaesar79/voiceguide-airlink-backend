"""racconto del tour: nome e saluto della guida, foto mostrate

Revision ID: d4b8f1a6c920
Revises: c7a91e5d2f30
Create Date: 2026-12-26
"""

from alembic import op
import sqlalchemy as sa


revision = "d4b8f1a6c920"
down_revision = "c7a91e5d2f30"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sessions", sa.Column("guide_name", sa.String(length=120), nullable=True))
    op.add_column("sessions", sa.Column("guide_greeting", sa.String(length=300), nullable=True))
    op.add_column("sessions", sa.Column("story_photos", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("sessions", "story_photos")
    op.drop_column("sessions", "guide_greeting")
    op.drop_column("sessions", "guide_name")
