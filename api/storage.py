"""LVLNet's storage: what is stored small, what gives way when it runs low, and GET /health.

The database plan has a hard limit on documents and indexes, all databases of the cluster together (Atlas free:
512 MB, until 2026-12-26; Flex: 5 GB). At the limit the database still reads but refuses every write, so nobody can
log in, and nothing that needs a login works: that stopped every upload on 2026-12-25, after the pictures of the
levels uploaded from the game had filled it. So:

  - Thumbnails are stored as JPEG (encode_thumbnail), a fifth of the PNGs kept before. Each start converts the PNGs
    that are left (shrink_thumbnails). A thumbnail with see-through parts stays PNG.
  - Within RESERVE_MB of the limit (STORAGE_LIMIT_MB, 5120 unless set: keep it at the plan's) LVLNet draws no more
    full pictures (room_for_pictures): a new level keeps the game's own thumbnail. Logins, votes and times go on.
  - A write refused for lack of room is a 503 {"reason": "full"}, not a bare 500 (main.py), and GET /health says so.

A database that is full refuses the conversion too. shrink_thumbnails then takes a part of the stored art kit out
first (the one big thing LVLNet can spare for a moment: this run draws with its unpacked copy), converts, and puts
it back as soon as twice its size is free.
"""
import asyncio
import io
import logging
import os
import time
from datetime import datetime, timezone

from bson import Binary
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from PIL import Image
from pymongo.errors import PyMongoError

from .db import client, db
from .utils import limiter

logger = logging.getLogger("lvlnet.storage")
router = APIRouter(tags=["health"])

MB = 1048576
LIMIT_MB = float(os.getenv("STORAGE_LIMIT_MB", "5120"))
RESERVE_MB = 40.0
JPEG_QUALITY = 90
USED_SECONDS = 60          # how long a measured size counts
PROBE_SECONDS = 15         # ... and an answer of GET /health
DETAILS_SECONDS = 900      # ... and its table of what is stored
THUMBNAIL_HOLDERS = ("levels", "packs", "pack_drafts")
KIT_CHUNKS = "render_kit.chunks"
SPARE_CHUNKS = 64          # 16 MB of the kit (GridFS keeps 255 KB a chunk)
FULL_RETRY_SECONDS = 5     # Atlas looks at the size only now and then: a write is tried again for up to 10 minutes
FULL_TRIES = 120


def is_full(error: BaseException) -> bool:
    """A write the database refused because there is no room (Atlas: 8000 "you are over your space quota, using
    513 MB of 512 MB"; a server of our own: 14031, out of disk space)."""
    return isinstance(error, PyMongoError) and ("space quota" in str(error).lower() or getattr(error, "code", None) == 14031)


# --------------------------------------------------------------------------- #
# Thumbnails
# --------------------------------------------------------------------------- #

def encode_thumbnail(img: Image.Image) -> dict:
    """`img`, already small enough, as LVLNet stores thumbnails: JPEG, or PNG when it has see-through parts."""
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        if img.getchannel("A").getextrema()[0] < 255:
            img.save(out, format="PNG", optimize=True)
            return {"data": Binary(out.getvalue()), "content_type": "image/png"}
    img.convert("RGB").save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return {"data": Binary(out.getvalue()), "content_type": "image/jpeg"}


def _smaller(png: bytes):
    """A stored PNG as encode_thumbnail makes it, or None when that isn't smaller (or it can't be read)."""
    try:
        with Image.open(io.BytesIO(png)) as img:
            img.load()
            new = encode_thumbnail(img)
    except Exception:
        return None
    return new if new["content_type"] != "image/png" and len(new["data"]) < len(png) else None


class _Spare:
    """A part of the stored kit, taken out while a full database is being shrunk."""

    def __init__(self):
        self.chunks, self.size = [], 0

    async def take(self) -> bool:
        if self.chunks:
            return True
        chunks = await db[KIT_CHUNKS].find({}).sort("n", -1).limit(SPARE_CHUNKS).to_list(SPARE_CHUNKS)
        if not chunks:
            return False
        ids = {"_id": {"$in": [c["_id"] for c in chunks]}}
        try:
            await db[KIT_CHUNKS].delete_many(ids)
        finally:   # what is really gone, also when the answer never came
            there = {c["_id"] async for c in db[KIT_CHUNKS].find(ids, {"_id": 1})}
            self.chunks = [c for c in chunks if c["_id"] not in there]
            self.size = sum(len(c["data"]) for c in self.chunks)
        logger.warning("the database is full: took %.1f MB of the art kit out for now", self.size / MB)
        return True

    async def put_back(self):
        if not self.chunks:
            return
        chunks = self.chunks
        while chunks:
            await _patiently(lambda: db[KIT_CHUNKS].insert_one(chunks[0]))
            chunks.pop(0)
        self.size = 0
        logger.warning("the art kit is whole again")


async def _patiently(write, spare: _Spare | None = None):
    """Runs `write` (a function that starts it). When the database is full: takes the spare part out, if one is
    given, and tries again until the write is taken."""
    for attempt in range(FULL_TRIES):
        try:
            return await write()
        except PyMongoError as e:
            if not is_full(e) or attempt == FULL_TRIES - 1:
                raise
            if spare is not None and not await spare.take():
                raise
            await asyncio.sleep(FULL_RETRY_SECONDS if attempt else 0)


async def shrink_thumbnails() -> dict:
    """Converts the PNG thumbnails stored before JPEG ones (see the header). One left as it is gets "kept", so the
    next start doesn't read it again. {"converted", "kept", "freed"}."""
    result = {"converted": 0, "kept": 0, "freed": 0}
    spare = _Spare()
    try:
        for name in THUMBNAIL_HOLDERS:
            left = {"thumbnail.content_type": "image/png", "thumbnail.kept": {"$ne": True}}
            ids = [d["_id"] async for d in db[name].find(left, {"_id": 1})]
            for _id in ids:
                doc = await db[name].find_one({"_id": _id, **left}, {"thumbnail": 1})
                if doc is None:
                    continue
                old = bytes(doc["thumbnail"]["data"])
                new = await asyncio.to_thread(_smaller, old)
                # Only while it is still that thumbnail: its author may send a new one meanwhile.
                same = {"_id": _id, **left, "$expr": {"$eq": [{"$binarySize": "$thumbnail.data"}, len(old)]}}
                change = {"$set": {"thumbnail": new} if new else {"thumbnail.kept": True}}
                await _patiently(lambda: db[name].update_one(same, change), spare)
                if new:
                    result["converted"] += 1
                    result["freed"] += len(old) - len(new["data"])
                else:
                    result["kept"] += 1
                if spare.chunks and result["freed"] > 2 * spare.size:
                    await spare.put_back()
    finally:
        if spare.chunks and result["freed"] < 2 * MB:
            logger.error("nothing much could be freed: %.1f MB of the art kit stay out, so that LVLNet can save. "
                         "Level pictures stop at the next start, until there is room and the kit is uploaded again.", spare.size / MB)
        else:
            await asyncio.shield(spare.put_back())
    _forget()
    return result


async def shrink_at_start():
    """The start's background job (main.py)."""
    try:
        r = await shrink_thumbnails()
        if r["converted"] or r["kept"]:
            logger.warning("thumbnails: %d converted (%.1f MB freed), %d kept", r["converted"], r["freed"] / MB, r["kept"])
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("converting the stored thumbnails stopped; the next start goes on")


# --------------------------------------------------------------------------- #
# Room
# --------------------------------------------------------------------------- #

_used = (-1e9, None)          # (when, MB)
_details = (-1e9, None)
_health = (-1e9, None)
_looking = asyncio.Lock()


def _forget():
    global _used, _details, _health
    _used = _details = _health = (-1e9, None)


async def used_mb() -> float | None:
    """What counts against the plan: the documents and indexes of every database here we may look at, in MB."""
    global _used
    if time.monotonic() - _used[0] < USED_SECONDS:
        return _used[1]
    total = None
    try:
        names = await client.list_database_names()
    except PyMongoError:
        names = [db.name]
    for name in names:
        if name in ("admin", "local", "config"):
            continue
        try:
            s = await client[name].command("dbStats")
            total = (total or 0.0) + (s.get("dataSize", 0) + s.get("indexSize", 0)) / MB
        except PyMongoError:
            pass
    _used = (time.monotonic(), total)
    return total


async def room_for_pictures() -> bool:
    """False within RESERVE_MB of the limit: no more full pictures, so logins and everything small go on."""
    used = await used_mb()
    return used is None or used < LIMIT_MB - RESERVE_MB


async def _what_is_stored() -> dict:
    """The biggest collections, and how much of the levels is pictures. Reads every level once: kept for a while."""
    global _details
    if time.monotonic() - _details[0] < DETAILS_SECONDS:
        return _details[1]
    sizes = {}
    for name in await db.list_collection_names():
        try:
            s = await db.command("collStats", name)
            sizes[name] = round((s.get("size", 0) + s.get("totalIndexSize", 0)) / MB, 1)
        except PyMongoError:
            pass
    size_of = lambda field: {"$sum": {"$cond": [{"$eq": [{"$type": field}, "binData"]}, {"$binarySize": field}, 0]}}
    levels = {}
    async for g in db.levels.aggregate([{"$group": {
        "_id": {"$ifNull": ["$hidden", False]}, "levels": {"$sum": 1},
        "with_picture": {"$sum": {"$cond": [{"$eq": [{"$type": "$image.data"}, "binData"]}, 1, 0]}},
        "pictures": size_of("$image.data"), "thumbnails": size_of("$thumbnail.data"),
    }}]):
        levels["unlisted" if g["_id"] else "public"] = {
            "levels": g["levels"], "with_picture": g["with_picture"],
            "pictures_mb": round(g["pictures"] / MB, 1), "thumbnails_mb": round(g["thumbnails"] / MB, 1),
        }
    used = await used_mb()
    found = {
        "biggest_mb": dict(sorted(sizes.items(), key=lambda kv: -kv[1])[:6]),
        "other_databases_mb": None if used is None else round(max(0.0, used - sum(sizes.values())), 1),
        "levels": levels,
    }
    _details = (time.monotonic(), found)
    return found


@router.get("/health")
@limiter.limit("60/minute")
async def health(request: Request):
    """Whether LVLNet can save. 200 {"status": "ok"}, or 503 with "full" (no room), "readonly" (the database refuses
    writes for another reason) or "down" (it can't be read either). With it: used_mb of limit_mb, whether new full pictures are
    still stored, and what takes the room."""
    global _health
    async with _looking:   # one look at a time, however many ask
        if time.monotonic() - _health[0] >= PROBE_SECONDS:
            _health = (time.monotonic(), await _look())
        body = _health[1]
    return JSONResponse(body, 200 if body["status"] == "ok" else 503)


async def _look() -> dict:
    try:
        await db.health.update_one({"_id": "probe"}, {"$set": {"at": datetime.now(timezone.utc)}}, upsert=True)
        status = "ok"
    except PyMongoError as e:
        status = "full" if is_full(e) else "readonly"
        try:
            await db.levels.find_one({}, {"_id": 1})
        except PyMongoError:
            status = "down"
        logger.warning("health: %s: %s %s", status, type(e).__name__, getattr(e, "code", None))
    body = {"status": status, "limit_mb": LIMIT_MB}
    if status != "down":
        used = await used_mb()
        body["used_mb"] = None if used is None else round(used, 1)
        body["new_pictures"] = await room_for_pictures()
        try:
            body["stored"] = await _what_is_stored()
        except PyMongoError:
            body["stored"] = None
    return body
