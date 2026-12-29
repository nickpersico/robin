"""add mcp_tool_calls table

A record of what connected apps did in Robin. Only adds a table.

Revision ID: c8f1a4d6e2b5
Revises: b3d9e5f1c7a2
Create Date: 2026-12-29 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c8f1a4d6e2b5'
down_revision = 'b3d9e5f1c7a2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'mcp_tool_calls',
        sa.Column('id', sa.String(length=20), nullable=False),
        sa.Column('called_at', sa.DateTime(), nullable=False),
        sa.Column('grant_id', sa.String(length=20), nullable=False),
        sa.Column('close_org_id', sa.String(length=64), nullable=False),
        sa.Column('tool', sa.String(length=64), nullable=False),
        sa.Column('record_id', sa.String(length=64), nullable=True),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_mcp_tool_calls_called_at', 'mcp_tool_calls', ['called_at'])
    op.create_index('ix_mcp_tool_calls_grant_id', 'mcp_tool_calls', ['grant_id'])
    op.create_index('ix_mcp_tool_calls_close_org_id', 'mcp_tool_calls', ['close_org_id'])


def downgrade():
    op.drop_table('mcp_tool_calls')
