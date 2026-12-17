"""merge alembic heads after upstream dograh-hq/main merge

Revision ID: b7e2c9d4a1f3
Revises: 7382d3120bcd, cdcf9f65913b, f01b2c3d4e63, f2e1d0c9b8a7
Create Date: 2026-12-17 00:00:00.000000

"""

from typing import Sequence, Union


# revision identifiers, used by Alembic.
revision: str = "b7e2c9d4a1f3"
down_revision: Union[str, Sequence[str], None] = (
    "7382d3120bcd",
    "cdcf9f65913b",
    "f01b2c3d4e63",
    "f2e1d0c9b8a7",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
