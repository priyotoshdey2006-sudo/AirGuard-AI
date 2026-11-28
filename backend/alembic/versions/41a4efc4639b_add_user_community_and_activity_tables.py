
"""Add user, community, chat, and travel activity tables.

Revision ID: 41a4efc4639b
Revises: 003_functional_geog_index
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# Revision identifiers.
revision: str = "41a4efc4639b"
down_revision: Union[str, None] = "003_functional_geog_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Users
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column(
            "full_name", sa.String(length=255),
            nullable=False, server_default=""
        ),
        sa.Column(
            "role", sa.String(length=50),
            nullable=False, server_default="USER"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    # 2. User profiles
    op.create_table(
        "user_profiles",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "sensitivity_level", sa.String(length=50),
            nullable=False, server_default="NORMAL"
        ),
        sa.Column("home_lat", sa.Float(), nullable=True),
        sa.Column("home_lon", sa.Float(), nullable=True),
        sa.Column("work_lat", sa.Float(), nullable=True),
        sa.Column("work_lon", sa.Float(), nullable=True),
        sa.Column(
            "notify_on_poor_aqi", sa.Boolean(),
            nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "alert_threshold_aqi", sa.Integer(),
            nullable=False, server_default="100"
        ),
        sa.UniqueConstraint("user_id"),
    )

    # 3. Community reports
    op.create_table(
        "community_reports",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "reporter_name", sa.String(length=100),
            nullable=False, server_default="Anonymous Citizen"
        ),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "description", sa.Text(),
            nullable=False, server_default=""
        ),
        sa.Column("category", sa.String(length=50), nullable=False),
        sa.Column(
            "severity", sa.Integer(),
            nullable=False, server_default="3"
        ),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("image_url", sa.String(length=500), nullable=True),
        sa.Column(
            "status", sa.String(length=50),
            nullable=False, server_default="PENDING"
        ),
        sa.Column(
            "upvotes_count", sa.Integer(),
            nullable=False, server_default="0"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_community_reports_latitude",
        "community_reports",
        ["latitude"],
    )
    op.create_index(
        "ix_community_reports_longitude",
        "community_reports",
        ["longitude"],
    )
    op.create_index(
        "ix_community_reports_created_at",
        "community_reports",
        ["created_at"],
    )

    # 4. Travel logs
    op.create_table(
        "travel_logs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("mode", sa.String(length=50), nullable=False),
        sa.Column(
            "origin_name", sa.String(length=200),
            nullable=False, server_default="Current Location"
        ),
        sa.Column(
            "destination_name", sa.String(length=200),
            nullable=False, server_default="Destination"
        ),
        sa.Column("distance_km", sa.Float(), nullable=False),
        sa.Column(
            "duration_minutes", sa.Float(),
            nullable=False, server_default="0.0"
        ),
        sa.Column(
            "avg_aqi_exposure", sa.Float(),
            nullable=False, server_default="50.0"
        ),
        sa.Column(
            "co2_emitted_kg", sa.Float(),
            nullable=False, server_default="0.0"
        ),
        sa.Column(
            "co2_saved_kg", sa.Float(),
            nullable=False, server_default="0.0"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_travel_logs_created_at",
        "travel_logs",
        ["created_at"],
    )

    # 5. Chat sessions
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "title", sa.String(length=200),
            nullable=False, server_default="Air Quality Inquiry"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    # 6. Chat messages
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(length=36),
            sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "context_json", sa.Text(),
            nullable=False, server_default="{}"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    # Drop dependent tables before their referenced tables.
    op.drop_table("chat_messages")
    op.drop_table("chat_sessions")

    op.drop_index(
        "ix_travel_logs_created_at",
        table_name="travel_logs",
    )
    op.drop_table("travel_logs")

    op.drop_index(
        "ix_community_reports_created_at",
        table_name="community_reports",
    )
    op.drop_index(
        "ix_community_reports_longitude",
        table_name="community_reports",
    )
    op.drop_index(
        "ix_community_reports_latitude",
        table_name="community_reports",
    )
    op.drop_table("community_reports")

    op.drop_table("user_profiles")

    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
