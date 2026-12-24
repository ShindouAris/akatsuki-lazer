"""Grant or revoke API moderator access as a server operator."""

import argparse
import asyncio

from sqlalchemy import update

from app.core.database import async_session_maker
from app.models.user import User


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user_id", type=int)
    parser.add_argument("access", choices=["grant", "revoke"])
    args = parser.parse_args()
    async with async_session_maker() as db:
        users = User.__table__
        result = await db.execute(update(users).where(users.c.id == args.user_id).values(
            is_moderator=args.access == "grant",
        ).returning(users.c.id))
        if result.scalar_one_or_none() is None:
            parser.error("User not found")
        await db.commit()


if __name__ == "__main__":
    asyncio.run(main())
