"""LVLNet's own copies of the pictures levels only link to.

A level posted with an Imgur link had no picture of its own: every client loaded Imgur's. Imgur can't be reached from
the United Kingdom, so players there saw no picture at all. The API therefore copies every linked picture
(level_pictures, pictures.py) and makes its thumbnail; from then on it is a level like one uploaded from the game, and
its link isn't sent any more (catalog.view), because every client takes the link first when there is one. The link
stays in the database, and `image_from` says which one the picture was copied from: a level that gets another link is
copied again.

It goes on for as long as the API runs: a level posted with a link later is copied right away (wake()). A link that
leads to no picture is written down (`copy_failed`) and tried again RETRY_HOURS later, TRIES times at most. Meanwhile
a player's game is asked for the level, so that its picture can be drawn (routes/fetch.py).
"""
import asyncio
import io
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import aiohttp
from bson import Binary
from PIL import Image

from . import level_store, pictures, storage
from .catalog import levels
from .db import db
from .pictures import link_of

logger = logging.getLogger("lvlnet.copies")

AT_ONCE = 3
EVERY_SECONDS = 600             # looks for something to do this often, and whenever a level is posted
BUSY_SECONDS = 300              # Imgur asks for patience, or can't be reached
RETRY_HOURS, TRIES = 20, 3
MAX_BYTES = 20 * 1024 * 1024
MAX_SIDE = 2048                 # as the pictures LVLNet draws
JPEG_QUALITY = 90
THUMBNAIL_BOUNDS = (640, 640)   # what the level browser showed of an Imgur picture
HOSTS = {"i.imgur.com", "imgur.com", "cdn.compuch.com"}      # nothing is ever loaded from anywhere else
AGENT = {"User-Agent": "Mozilla/5.0 (compatible; LVLNet)"}
IMGUR_ID = re.compile(r"^[A-Za-z0-9]{5,10}$")
META = re.compile(r"<meta\b[^>]*>", re.I)

_wake = asyncio.Event()


class NoPicture(Exception):
    """The link leads to no picture, now or later."""


class Busy(Exception):
    """Not now: the same link may work in a few minutes."""


def wake():
    """A level was posted with a link."""
    _wake.set()


# --------------------------------------------------------------------------- #
# Which levels
# --------------------------------------------------------------------------- #

def _due(level: dict) -> bool:
    failed = level.get("copy_failed") or {}
    if failed.get("link") != link_of(level):
        return True
    at = failed["at"] if failed["at"].tzinfo else failed["at"].replace(tzinfo=timezone.utc)
    return failed["tries"] < TRIES and at < datetime.now(timezone.utc) - timedelta(hours=RETRY_HOURS)


# --------------------------------------------------------------------------- #
# From the link to the picture
# --------------------------------------------------------------------------- #

def imgur_id(link: str) -> str | None:
    """The id at the end of an Imgur link, as every client reads it: after the last "/" or "-", without an ending."""
    path = link.split("?")[0].split("#")[0].rstrip("/")
    found = path[max(path.rfind("-"), path.rfind("/")) + 1:].split(".")[0]
    return found if IMGUR_ID.match(found) else None


async def _load(session, url: str):
    """(address it ended at, bytes) of a page or picture on one of HOSTS."""
    for _ in range(4):
        if urlsplit(url).scheme != "https" or urlsplit(url).hostname not in HOSTS:
            raise NoPicture(f"leads to {urlsplit(url).hostname}")
        try:
            async with session.get(url, allow_redirects=False) as r:
                if r.status in (301, 302, 303, 307, 308):
                    url = str(r.url.join(type(r.url)(r.headers.get("Location", ""))))
                    continue
                if r.status == 429 or r.status >= 500:
                    raise Busy(f"{r.url.host} answered {r.status}")
                if r.status != 200:
                    raise NoPicture(f"{r.url.host} answered {r.status}")
                data = await r.content.read(MAX_BYTES + 1)
                while len(data) <= MAX_BYTES and (more := await r.content.read(MAX_BYTES + 1 - len(data))):
                    data += more
                if len(data) > MAX_BYTES:
                    raise NoPicture("too big")
                return url, data
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise Busy(type(e).__name__)
    raise NoPicture("leads in a circle")


async def _named_in(session, page: str) -> str:
    """The picture a page names as its own (og:image): an album's first one, or a level's on the CompUCH CDN."""
    _, data = await _load(session, page)
    for tag in META.findall(data.decode("utf-8", "replace")):
        if re.search(r"""property=["']og:image["']""", tag, re.I) and (found := re.search(r"""content=["']([^"']+)["']""", tag, re.I)):
            return found[1].replace("&amp;", "&").split("?")[0]
    raise NoPicture("the page names no picture")


async def find(session, link: str) -> bytes:
    """The bytes of the picture behind a level's link."""
    if urlsplit(link).hostname == "cdn.compuch.com":
        return (await _load(session, await _named_in(session, link)))[1]
    found = imgur_id(link)
    if found is None:
        raise NoPicture("no Imgur link")
    try:
        ended, data = await _load(session, f"https://i.imgur.com/{found}.png")
        if not ended.endswith("/removed.png"):
            return data
    except NoPicture:
        pass
    return (await _load(session, await _named_in(session, f"https://imgur.com/a/{found}")))[1]      # the id of an album


def _own(data: bytes) -> tuple[dict, dict]:
    """(image, thumbnail) to store. A JPEG that isn't too big stays as it is, to the byte."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            as_it_is = img.format == "JPEG" and max(img.size) <= MAX_SIDE
            img = img.convert("RGBA") if img.mode in ("P", "LA", "PA") else img
            if img.mode == "RGBA":
                flat = Image.new("RGB", img.size, (0, 0, 0))
                flat.paste(img, mask=img.getchannel("A"))
                img = flat
            img = img.convert("RGB")
    except Exception as e:
        raise NoPicture(f"not a picture: {type(e).__name__}")
    if not as_it_is:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        data = out.getvalue()
    img.thumbnail(THUMBNAIL_BOUNDS, Image.LANCZOS)
    return {"data": Binary(data), "content_type": "image/jpeg"}, storage.encode_thumbnail(img)


# --------------------------------------------------------------------------- #
# The job
# --------------------------------------------------------------------------- #

async def copy(session, level: dict) -> bool:
    """One level. False when its link leads to no picture."""
    code, link = level["code"], link_of(level)
    try:
        image, thumbnail = await asyncio.to_thread(_own, await find(session, link))
    except NoPicture as why:
        tries = (level.get("copy_failed") or {}).get("tries", 0) if (level.get("copy_failed") or {}).get("link") == link else 0
        await level_store.update(db, {"_id": level["_id"], "imgur_url": level["imgur_url"]}, {
            "$set": {"copy_failed": {"link": link, "why": str(why)[:200], "at": datetime.now(timezone.utc), "tries": tries + 1}}})
        logger.warning("no picture behind the link of %s: %s", code, why)
        return False
    # The picture is stored before the level says it has it, so there is one to show at every moment.
    change = {"image": await pictures.store(db, code, "image", image), "image_from": link}
    if not level.get("thumbnail") or level.get("image_from"):
        change["thumbnail"] = await pictures.store(db, code, "thumbnail", thumbnail)
    same = {"_id": level["_id"], "imgur_url": level["imgur_url"], "picture_state": {"$ne": "wrong_author"}}
    if not (await level_store.update(db, same, {"$set": change, "$unset": {"copy_failed": ""}})).matched_count:
        if not await db.levels.find_one({"code": code}, {"_id": 1}):
            await pictures.drop(db, code)       # deleted meanwhile
    return True


async def _round() -> bool:
    """Everything there is to do now. False when it has to wait for Imgur."""
    from .routes.fetch import queue_picture

    await levels.ready()
    for level in list(levels.by_id.values()):       # nothing at all to show, and never tried
        if not (link_of(level) or level.get("image") or level.get("thumbnail") or level.get("picture_state")):
            await queue_picture(level["code"])
    todo = [level for level in levels.only_linked() if _due(level)]
    if not todo:
        return True
    done, dead, busy = 0, [], []

    async def worker(session):
        nonlocal done
        while todo and not busy:
            if not await storage.room_for_pictures():
                todo.clear()
                return
            level = todo.pop()
            try:
                if await copy(session, level):
                    done += 1
                else:
                    dead.append(level)
            except Busy as why:
                busy.append(str(why))

    async with aiohttp.ClientSession(headers=AGENT, timeout=aiohttp.ClientTimeout(total=60)) as session:
        await asyncio.gather(*(worker(session) for _ in range(AT_ONCE)))
    levels.stale()
    for level in dead:
        if not level.get("image"):
            await queue_picture(level["code"])
    logger.warning("copied %d linked pictures, %d links lead to none%s", done, len(dead), f"; waiting: {busy[0]}" if busy else "")
    return not busy


async def keep_copying():
    while True:
        _wake.clear()
        pause = EVERY_SECONDS
        try:
            if not await _round():
                pause = BUSY_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[copies] stopped for now: {type(e).__name__}: {e}")
        try:
            await asyncio.wait_for(_wake.wait(), pause)
        except asyncio.TimeoutError:
            pass
