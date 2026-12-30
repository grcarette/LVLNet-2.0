"""Who made a level uploaded from the game, on Discord.

The game names its players by a game account (gsid); Discord, the bot and compuch.gg by a Discord ID. A player who
linked their game to compuch.gg logs in here with a ticket that names both, and `compuch_claims` keeps the pair
(api/auth.py): a compuch.gg account's id is its Discord ID. So a level uploaded from the game gets its author's
Discord ID in `creators`, as the bot's levels have. All of a player's levels then stand under one name and picture,
however each was posted, and its author can remove one from Discord too.

Only a level without a Discord creator is credited: whoever the bot's users picked stays. So does nobody for a level
the game says another player made (picture_state "wrong_author", api/routes/fetch.py). A player who links their game
later is credited at that login, and each start does it for everybody (credit_all). A creator LVLNet has no name for
gets the one from the game, marked `seeded`: the bot puts Discord's in its place (cogs/forum_queue.py).
"""
import logging

from pymongo.errors import DuplicateKeyError

from . import level_store
from .catalog import levels
from .db import db

logger = logging.getLogger("lvlnet.links")

UNCREDITED = {"creators": {"$in": [[], None]}, "picture_state": {"$ne": "wrong_author"}}      # None: no such field either


def discord_id(account) -> int | None:
    """The Discord ID of a compuch.gg account; None for an id that isn't one."""
    text = str(account or "")
    if not text.isdigit() or not 17 <= len(text) <= 20 or int(text) >= 2 ** 63:
        return None
    return int(text)


async def linked_discord(gsid: str) -> int | None:
    """The Discord ID behind a game account, or None when it isn't linked to compuch.gg."""
    claim = await db.compuch_claims.find_one({"gsid": gsid}, {"user": 1})
    return discord_id(claim.get("user")) if claim else None


async def same_player(gsid: str, other: str) -> bool:
    """Whether two game accounts are one player's: the same, or linked to the same compuch.gg account."""
    if gsid == other:
        return True
    discord = await linked_discord(gsid)
    return discord is not None and discord == await linked_discord(other)


async def someone_elses(author: str, uploader: str | None) -> bool:
    """Whether the game's author of a level and the player who uploaded it are two people. False when nothing tells:
    the game's accounts got new ids (with dashes) when it changed servers, and an id from before that, on an old level,
    can't be compared with today's."""
    if not author or not uploader or ("-" in author) != ("-" in uploader):
        return False
    return not await same_player(author, uploader)


async def name_creator(discord: int, name: str | None, seeded: bool = True) -> None:
    """Gives a creator a name if LVLNet has none: without one a level still shows its game account. seeded: the bot
    puts Discord's in its place."""
    await levels.ready()
    if levels.names.get(discord):
        return
    try:
        new = {"discord_id": discord, "username": (name or "").strip() or "Player", **({"seeded": True} if seeded else {})}
        await level_store.name_user(db, {"discord_id": discord}, {"$setOnInsert": new}, upsert=True)
        levels.stale()
    except DuplicateKeyError:
        pass      # named at the same moment by another request


async def credit(gsid: str) -> int:
    """Credits the levels `gsid` uploaded from the game to its Discord account, if it is linked. How many."""
    await levels.ready()
    level = next((level for level in map(levels.by_id.get, levels.by_gsid.get(gsid, ())) if _uncredited(level)), None)
    discord = await linked_discord(gsid) if level else None
    if discord is None:
        return 0
    await name_creator(discord, level.get("author_name"))
    done = await level_store.update_many(db, {"author_gsid": gsid, **UNCREDITED}, {"$set": {"creators": [discord]}})
    levels.stale()
    return done.modified_count


def _uncredited(level: dict) -> bool:
    return not level.get("creators") and level.get("picture_state") != "wrong_author"      # UNCREDITED


async def recredit(gsid: str, old: int | None, new: int | None) -> None:
    """An admin gave the game account to another compuch.gg account, or freed it (new None): the levels that were
    credited through the old one follow. A level posted by its code keeps the creators picked for it."""
    if old is not None and old != new:
        await level_store.update_many(
            db, {"author_gsid": gsid, "source": {"$ne": "code"}, "creators": [old]}, {"$set": {"creators": []}}
        )
        levels.stale()
    await credit(gsid)


async def credit_all() -> int:
    """Every level uploaded from the game whose author is linked by now: each start (main.py)."""
    done = 0
    try:
        await levels.ready()
        waiting = {level["author_gsid"] for level in levels.by_id.values() if level.get("author_gsid") and _uncredited(level)}
        async for claim in db.compuch_claims.find({}, {"_id": 0, "gsid": 1}):
            if claim["gsid"] in waiting:
                done += await credit(claim["gsid"])
        if done:
            logger.warning("credited %d levels uploaded from the game to their authors' Discord accounts", done)
    except Exception:
        logger.exception("crediting the levels from the game stopped; the next start goes on")
    return done
