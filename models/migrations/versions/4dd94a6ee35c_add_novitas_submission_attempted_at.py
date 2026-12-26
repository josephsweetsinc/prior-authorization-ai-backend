"""add_novitas_submission_attempted_at.

Revision ID: 4dd94a6ee35c
Revises: 4b883d68e0eb
Create Date: 2026-12-18 00:00:00.000000

Adds ambulance_requests.novitas_submission_attempted_at, set right
before the outbound fax to Novitas is sent and checked on every
submit_to_novitas call - a timed-out send may have reached Novitas
even though we never got the response that would record it as
SUBMITTED, so a retry must not auto-resend the PHI package on the
strength of novitas_status alone.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '4dd94a6ee35c'
down_revision: str | Sequence[str] | None = '4b883d68e0eb'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'ambulance_requests',
        sa.Column(
            'novitas_submission_attempted_at',
            sa.TIMESTAMP(timezone=True),
            nullable=True,
            comment=(
                'Set just before faxing the Novitas PA package, before '
                'novitas_status moves to SUBMITTED - lets a retry after '
                'a timed-out send detect that an earlier attempt may '
                'have already reached Novitas, instead of resending'
            ),
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('ambulance_requests', 'novitas_submission_attempted_at')
