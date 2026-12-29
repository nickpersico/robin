"""add oauth tables

Robin's own OAuth sign-in for MCP clients: known clients, connections,
one-time codes and tokens. Only adds tables.

Revision ID: b3d9e5f1c7a2
Revises: a7f3c2e1b9d4
Create Date: 2026-12-29 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b3d9e5f1c7a2'
down_revision = 'a7f3c2e1b9d4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'oauth_clients',
        sa.Column('id', sa.String(length=20), nullable=False),
        sa.Column('client_id', sa.String(length=512), nullable=False),
        sa.Column('registration', sa.String(length=8), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('redirect_uris', sa.JSON(), nullable=False),
        sa.Column('token_endpoint_auth_method', sa.String(length=32), nullable=False),
        sa.Column('secret_hash', sa.String(length=64), nullable=True),
        sa.Column('registered_from', sa.String(length=64), nullable=True),
        sa.Column('metadata_expires_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('client_id'),
    )
    op.create_index('ix_oauth_clients_created_at', 'oauth_clients', ['created_at'])

    op.create_table(
        'oauth_grants',
        sa.Column('id', sa.String(length=20), nullable=False),
        sa.Column('client_pk', sa.String(length=20), nullable=False),
        sa.Column('user_id', sa.String(length=20), nullable=False),
        sa.Column('scope', sa.String(length=128), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('last_used_at', sa.DateTime(), nullable=True),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('revoked_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['client_pk'], ['oauth_clients.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_oauth_grants_client_pk', 'oauth_grants', ['client_pk'])
    op.create_index('ix_oauth_grants_user_id', 'oauth_grants', ['user_id'])

    op.create_table(
        'oauth_codes',
        sa.Column('code_hash', sa.String(length=64), nullable=False),
        sa.Column('client_pk', sa.String(length=20), nullable=False),
        sa.Column('user_id', sa.String(length=20), nullable=False),
        sa.Column('scope', sa.String(length=128), nullable=False),
        sa.Column('redirect_uri', sa.Text(), nullable=False),
        sa.Column('code_challenge', sa.String(length=128), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('grant_id', sa.String(length=20), nullable=True),
        sa.ForeignKeyConstraint(['client_pk'], ['oauth_clients.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id']),
        sa.PrimaryKeyConstraint('code_hash'),
    )
    op.create_index('ix_oauth_codes_client_pk', 'oauth_codes', ['client_pk'])
    op.create_index('ix_oauth_codes_expires_at', 'oauth_codes', ['expires_at'])

    op.create_table(
        'oauth_tokens',
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('grant_id', sa.String(length=20), nullable=False),
        sa.Column('kind', sa.String(length=8), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('replaced_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id']),
        sa.PrimaryKeyConstraint('token_hash'),
    )
    op.create_index('ix_oauth_tokens_grant_id', 'oauth_tokens', ['grant_id'])
    op.create_index('ix_oauth_tokens_expires_at', 'oauth_tokens', ['expires_at'])


def downgrade():
    op.drop_table('oauth_tokens')
    op.drop_table('oauth_codes')
    op.drop_table('oauth_grants')
    op.drop_table('oauth_clients')
