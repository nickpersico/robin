"""add acts_from to queues

When a Lead List last started. Leads created earlier are never acted on.
Existing lists keep it empty until they are next started, and work as before.

Revision ID: d4a7c2e9f6b1
Revises: c8f1a4d6e2b5
Create Date: 2026-12-30 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd4a7c2e9f6b1'
down_revision = 'c8f1a4d6e2b5'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('queues', sa.Column('acts_from', sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column('queues', 'acts_from')
