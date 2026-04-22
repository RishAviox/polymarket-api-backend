"""Add MarketSyncStatus table

Revision ID: add_market_sync_status
Revises: 
Create Date: 2026-02-16

"""
from alembic import op
import sqlalchemy as sa
from datetime import datetime


# revision identifiers, used by Alembic.
revision = 'add_market_sync_status'
down_revision = None  # Update this with your latest migration ID
branch_labels = None
depends_on = None


def upgrade():
    # Create market_sync_status table
    op.create_table(
        'market_sync_status',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('status_type', sa.String(length=20), nullable=False),
        sa.Column('last_offset', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('total_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_synced_at', sa.DateTime(), nullable=True),
        sa.Column('is_syncing', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('sync_started_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('status_type', name='uq_market_sync_status_type')
    )
    
    # Create index on status_type for faster lookups
    op.create_index('ix_market_sync_status_status_type', 'market_sync_status', ['status_type'])
    
    # Insert initial records for each status type
    op.execute("""
        INSERT INTO market_sync_status (status_type, last_offset, total_count, is_syncing, created_at, updated_at)
        VALUES 
            ('active', 0, 0, false, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
            ('closed', 0, 0, false, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
            ('resolved', 0, 0, false, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
    """)


def downgrade():
    # Drop index
    op.drop_index('ix_market_sync_status_status_type', table_name='market_sync_status')
    
    # Drop table
    op.drop_table('market_sync_status')
