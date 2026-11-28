"""Add lossless payload and timezone metadata columns to aqi_cache.

Revision ID: 004_aqi_cache_payload
Revises: 41a4efc4639b
Create Date: 2026-11-28 23:45:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "004_aqi_cache_payload"
down_revision: Union[str, None] = "41a4efc4639b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("aqi_cache", sa.Column("timezone", sa.String(length=64), nullable=True))
    op.add_column("aqi_cache", sa.Column("utc_offset_seconds", sa.Integer(), nullable=True))
    op.add_column("aqi_cache", sa.Column("raw_payload_json", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("aqi_cache", "raw_payload_json")
    op.drop_column("aqi_cache", "utc_offset_seconds")
    op.drop_column("aqi_cache", "timezone")
