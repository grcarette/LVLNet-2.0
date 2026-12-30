"""Every change to a level goes through here, so that the copy the API answers from (catalog.py) hears of it.

A changed level gets the database's own time in `changed`; one that is gone leaves its _id in `level_removals` for
REMOVALS_KEPT_DAYS. Both are looked up by an index, so finding out what is new reads only what is new. The bot writes
levels too (handlers/data_handler.py), with its own connection: that is why these take the database.

A level changed by hand, in Atlas or with a script that goes around this, is noticed at the API's next full look
(catalog.FULL_SECONDS) or its next start.
"""
from bson import ObjectId

from . import pictures

REMOVALS = "level_removals"
REMOVALS_KEPT_DAYS = 30


def stamped(change: dict) -> dict:
    return {**change, "$currentDate": {**change.get("$currentDate", {}), "changed": True}}


async def insert(db, level: dict):
    """A new level. Its _id."""
    level.setdefault("_id", ObjectId())
    await db.levels.update_one(
        {"_id": level["_id"]}, stamped({"$setOnInsert": {k: v for k, v in level.items() if k != "_id"}}), upsert=True)
    return level["_id"]


async def update(db, query: dict, change: dict):
    """update_one. The result counts a level that already was like that as modified: put what may differ in the query
    when that matters."""
    return await db.levels.update_one(query, stamped(change))


async def update_many(db, query: dict, change: dict):
    return await db.levels.update_many(query, stamped(change))


async def remove(db, query: dict) -> bool:
    """Takes one level out, with its pictures. Whether there was one."""
    level = await db.levels.find_one_and_delete(query, {"code": 1})
    if level is None:
        return False
    await db[REMOVALS].update_one({"_id": level["_id"]}, {"$set": {"code": level["code"]}, "$currentDate": {"at": True}}, upsert=True)
    if not await db.levels.find_one({"code": level["code"]}, {"_id": 1}):
        await pictures.drop(db, level["code"])
    return True


async def name_user(db, query: dict, change: dict, upsert: bool = False):
    """A creator's name, new or changed (`users`): every level of theirs shows it."""
    return await db.users.update_one(query, stamped(change), upsert=upsert)
