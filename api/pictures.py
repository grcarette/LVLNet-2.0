"""The levels' pictures: `level_pictures`, one document for each, {_id: "ABCD-1234/image", data, content_type}.

They were kept inside the levels until 2026-12-30. A picture is a thousand times the size of the rest of a level, and
the database reads whole documents: looking through the levels read every picture as well. Now a level only says which
it has: its `image` (up to 2048 px) and `thumbnail` are {content_type, size}. One from before still has the picture
itself (`data`) in there; load() finds it in either place.

move_all moves those, once, a few minutes after the first start with this code: the bot is deployed next to the API
and must know both places by then. Until it begins, new pictures go into the levels as before.
tools/pictures_back.py puts them all back, for going back to older code.

The pictures asked for lately are kept in memory (KEPT_MB).
"""
import asyncio
import hashlib
import logging
from collections import OrderedDict

logger = logging.getLogger("lvlnet.pictures")

PICTURES = "level_pictures"
KINDS = ("image", "thumbnail")
SETTLE_SECONDS = 300
KEPT_MB = 128
_INSIDE = {"$or": [{f"{kind}.data": {"$exists": True}} for kind in KINDS]}

apart = False         # new pictures go into level_pictures


class _Kept:
    """The last pictures asked for, up to KEPT_MB: key -> (data, content_type, etag)."""

    def __init__(self):
        self.all, self.size = OrderedDict(), 0

    def get(self, key):
        found = self.all.get(key)
        if found:
            self.all.move_to_end(key)
        return found

    def put(self, key, picture):
        self.drop(key)
        self.all[key] = picture
        self.size += len(picture[0])
        while self.size > KEPT_MB * 1048576:
            self.size -= len(self.all.popitem(last=False)[1][0])

    def drop(self, key):
        old = self.all.pop(key, None)
        if old:
            self.size -= len(old[0])


_kept = _Kept()
_changes = 0          # one more with every picture stored or dropped


def link_of(level: dict) -> str:
    return (level.get("imgur_url") or "").strip()


def has_own(level: dict) -> bool:
    """Whether the picture stored for a level is the one to show: not when it was copied (copies.py) from a link the
    level no longer has."""
    return level.get("image") is not None and level.get("image_from", link_of(level)) == link_of(level)


def _key(code: str, kind: str) -> str:
    return f"{code}/{kind}"


async def _put(db, code: str, kind: str, picture: dict) -> dict:
    await db[PICTURES].replace_one({"_id": _key(code, kind)}, {"data": picture["data"], "content_type": picture["content_type"]}, upsert=True)
    return {"content_type": picture["content_type"], "size": len(picture["data"])}


async def store(db, code: str, kind: str, picture: dict | None) -> dict | None:
    """Keeps a picture ({data, content_type}). What the level gets as its `image` or `thumbnail`."""
    if picture is None:
        return None
    global _changes
    ref = await _put(db, code, kind, picture) if apart else picture
    _changes += 1
    _kept.drop(_key(code, kind))
    return ref


async def drop(db, code: str, *kinds: str):
    """The level is gone, or has no such picture any more."""
    global _changes
    keys = [_key(code, kind) for kind in kinds or KINDS]
    await db[PICTURES].delete_many({"_id": {"$in": keys}})
    _changes += 1
    for key in keys:
        _kept.drop(key)


async def load(db, code: str, kind: str):
    """(data, content_type, etag) of a level's picture, or None."""
    key = _key(code, kind)
    found = _kept.get(key)
    if found is None:
        before = _changes
        picture = await db[PICTURES].find_one({"_id": key})
        if picture is None:
            level = await db.levels.find_one({"code": code}, {"_id": 0, kind: 1})
            picture = (level or {}).get(kind)
            if not picture or "data" not in picture:
                return None
        data = bytes(picture["data"])
        found = (data, picture.get("content_type") or "image/jpeg", '"%s"' % hashlib.sha1(data).hexdigest()[:20])
        if apart and before == _changes:
            _kept.put(key, found)
    return found


# --------------------------------------------------------------------------- #
# Moving the pictures from before out of the levels
# --------------------------------------------------------------------------- #

async def look(db) -> bool:
    """At the start: whether the move has begun. True when it is finished too."""
    global apart
    state = await db.meta.find_one({"_id": "pictures"}) or {}
    apart = bool(state)
    return bool(state.get("done"))


async def move_all(db, settle: float = SETTLE_SECONDS) -> int:
    """How many pictures were moved. Can stop anywhere: the next start goes on."""
    global apart
    if await look(db):
        return 0
    if not apart:
        await asyncio.sleep(settle)
        await db.meta.update_one({"_id": "pictures"}, {"$currentDate": {"begun": True}}, upsert=True)
        apart = True
    moved = await _move(db)
    moved += await _move(db)        # one that was being stored as this began
    await db.meta.update_one({"_id": "pictures"}, {"$currentDate": {"done": True}, "$inc": {"moved": moved}})
    logger.warning("moved %d pictures out of the levels", moved)
    return moved


async def _move(db) -> int:
    moved = 0
    ids = [level["_id"] async for level in db.levels.find(_INSIDE, {"_id": 1})]
    for _id in ids:
        level = await db.levels.find_one({"_id": _id}, {"code": 1, **{kind: 1 for kind in KINDS}})
        for kind in KINDS:
            picture = (level or {}).get(kind)
            if not picture or "data" not in picture:
                continue
            # Never over a newer one, and the level's own goes only while it is still this one.
            ref = {"content_type": picture["content_type"], "size": len(picture["data"])}
            await db[PICTURES].update_one({"_id": _key(level["code"], kind)}, {"$setOnInsert": dict(picture)}, upsert=True)
            same = {"_id": _id, "$expr": {"$eq": [{"$binarySize": f"${kind}.data"}, len(picture["data"])]}, f"{kind}.data": {"$exists": True}}
            moved += (await db.levels.update_one(same, {"$set": {kind: ref}})).modified_count
        await asyncio.sleep(0.01)       # the requests come first
    return moved


async def put_back(db) -> int:
    """For going back to code from before: every picture into its level again. None stays in level_pictures, or it would
    hide what that code stores once this one is back."""
    await db.meta.delete_one({"_id": "pictures"})
    back = 0
    ids = [picture["_id"] async for picture in db[PICTURES].find({}, {"_id": 1})]
    for key in ids:
        picture = await db[PICTURES].find_one({"_id": key})
        code, _, kind = key.rpartition("/")
        full = {"data": picture["data"], "content_type": picture["content_type"]}
        back += (await db.levels.update_one({"code": code, kind: {"$ne": None}, f"{kind}.data": {"$exists": False}}, {"$set": {kind: full}})).modified_count
        await db[PICTURES].delete_one({"_id": key})
    return back
