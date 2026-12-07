"""GitHub account identity resolution for ``developers`` rows.

GitHub usernames are mutable and reusable; the numeric account id is not.
A developer row therefore belongs to a GitHub account *id*:

* the same account id under a new username keeps its row (rename);
* a username now held by a different account never adopts the old row.
  The stale row is *parked* under a placeholder username so the new account
  gets its own row, and no data, OAuth token or session crosses accounts.

The placeholder contains ``~``, which is not valid in a GitHub login, so it
can never collide with a real username. The parked row keeps its id, data,
sessions and token; its real username is restored the next time that
account signs in or is synced (both look rows up by account id first).
"""

from __future__ import annotations

import logging

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Developer

logger = logging.getLogger("trace.identity")

PARKED_USERNAME_PREFIX = "~former-"


def parked_username(developer_id: int) -> str:
    return f"{PARKED_USERNAME_PREFIX}{developer_id}"


def is_known_github_id(github_id: object) -> bool:
    return isinstance(github_id, int) and not isinstance(github_id, bool) and (
        github_id > 0
    )


async def claim_username(
    session: AsyncSession, *, github_id: int, username: str
) -> int | None:
    """Free ``username`` for account ``github_id``; return that account's row.

    Locks the account's row and the row currently holding ``username`` for
    the rest of the caller's transaction. A holder that is not provably the
    same account (different or unknown ``github_id``) is parked. Returns the
    id of the row already owned by ``github_id``, or None when the caller
    must insert one.
    """
    rows = (
        await session.execute(
            select(Developer.id, Developer.github_id, Developer.username)
            .where(
                or_(Developer.github_id == github_id, Developer.username == username)
            )
            .order_by(Developer.id)
            .with_for_update()
        )
    ).all()
    own_id = next((row.id for row in rows if row.github_id == github_id), None)
    for row in rows:
        if row.username == username and row.id != own_id:
            await session.execute(
                update(Developer)
                .where(Developer.id == row.id)
                .values(username=parked_username(row.id))
            )
            logger.warning(
                "username %s moved to GitHub account %s; parked developer %s "
                "(account %s)",
                username,
                github_id,
                row.id,
                row.github_id,
            )
    return own_id
