<%!
import json
%>\
"""${message}

Revision ID: ${up_revision}
Revises:${f" {down_revision}" if isinstance(down_revision, str) else (f" {', '.join(down_revision)}" if down_revision else "")}
Create Date: ${create_date}
"""

from collections.abc import Sequence
% if (upgrades and "sa." in upgrades) or (downgrades and "sa." in downgrades) or (upgrades and "op." in upgrades) or (downgrades and "op." in downgrades) or imports:

% if (upgrades and "sa." in upgrades) or (downgrades and "sa." in downgrades):
import sqlalchemy as sa
% endif
% if (upgrades and "op." in upgrades) or (downgrades and "op." in downgrades):
from alembic import op
% endif
% if imports:
${imports}
% endif
% endif

# revision identifiers, used by Alembic.
revision: str = ${json.dumps(up_revision)}
down_revision: str | Sequence[str] | None = ${"None" if down_revision is None else json.dumps(down_revision)}
branch_labels: str | Sequence[str] | None = ${"None" if branch_labels is None else json.dumps(branch_labels)}
depends_on: str | Sequence[str] | None = ${"None" if depends_on is None else json.dumps(depends_on)}


def upgrade() -> None:
    """Upgrade schema."""
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    """Downgrade schema."""
    ${downgrades if downgrades else "pass"}
