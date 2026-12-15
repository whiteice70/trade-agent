"""initial schema (all business tables)

Revision ID: 0001_initial
Revises:
Create Date: 2026-01-05

The initial migration creates the full ORM schema from app.models metadata; downgrade drops all
tables in reverse dependency order (safe for the local SQLite demo database).
"""
from alembic import op

from app.models import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
