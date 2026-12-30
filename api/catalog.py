"""Every level, without its pictures, in memory: what the API answers nearly every question about levels from.

There are few levels and they change rarely, but they are asked for all the time: every open level browser takes a
mode's whole list, every ranked match draws its stages. So the database is asked only what changed since the last look
(an index on `changed`, see level_store.py), at most every LOOK_SECONDS and only when somebody asks. The API's own
changes call stale(), so they show at once; the bot's show within LOOK_SECONDS. A full look at the start and every
FULL_SECONDS finds what was changed by hand.

While the database can't be reached, the levels are answered as they were last known.

view() is what the clients get for a level:
  * creators: the Discord creators (`creators`, named in `users`) as {id, username}. The in-game author of a level
    uploaded from the game (`author_gsid`, `author_name`) is one too when no Discord creator has a name to show, or
    when one of them has none yet and the author isn't among the named ones: the two are the same person, often under
    two names. An organizer's hidden upload credited by name only gives {id: null, username: author_name}.
  * thumbnailUrl, imageUrl: null without such a picture.
  * imgur_url: empty when the level has its own picture. Every client takes the link first when there is one, and Imgur
    can't be reached from everywhere (copies.py).
"""
import asyncio
import gzip
import hashlib
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone

from pymongo.errors import PyMongoError

from .db import db
from .level_store import REMOVALS
from .pictures import has_own, link_of

logger = logging.getLogger("lvlnet.catalog")

LOOK_SECONDS = 10
FULL_SECONDS = 6 * 3600
OVERLAP = timedelta(seconds=60)      # a change is dated before it can be seen: look back a little each time
BACK_OFF_SECONDS = 10
PATIENCE_SECONDS = 4                 # with a database that doesn't answer, when there are levels to show
SHOWN = ("name", "code", "imgur_url", "mode", "tournament_legal")
FIELDS = {**{f: 1 for f in SHOWN}, "hidden": 1, "under_review": 1, "creators": 1, "author_gsid": 1, "author_name": 1, "changed": 1,
          "picture_state": 1, "image_from": 1, "copy_failed": 1, "image.content_type": 1, "image.size": 1, "thumbnail.content_type": 1, "thumbnail.size": 1}


def _fold(name) -> str:
    text = str(name or "").strip()
    return "".join(c.lower() if c.isascii() else c for c in text)      # as the database's $toLower does


class Levels:
    def __init__(self):
        self.by_id = {}             # _id -> the level's document
        self.by_code = {}           # code -> _id
        self.by_gsid = {}           # game account -> {_id}
        self.by_discord = {}        # Discord ID -> {_id}
        self.legal = {}             # _id -> None: tournament legal and public, the random draw's levels
        self.names = {}             # Discord ID -> name
        self.version = 0
        self._lists = {}            # (mode, legal only) -> (version, body, gzipped, etag)
        self._pool = (-1, [])
        self._since = {"levels": None, "users": None, REMOVALS: None}
        self._looked = self._full = float("-inf")
        self._fresh = False
        self._lock = asyncio.Lock()
        self._listing = asyncio.Lock()
        self._reading = None        # the full look in the background

    # ---- Keeping up ------------------------------------------------------------------------------------------------

    def stale(self):
        """Something was changed just now: the next question looks first."""
        self._fresh = False

    async def ready(self):
        """Before every answer."""
        now = time.monotonic()
        if self._fresh and now - self._looked < LOOK_SECONDS:
            return
        async with self._lock:
            if self._fresh and time.monotonic() - self._looked < LOOK_SECONDS:
                return
            self._fresh = True      # a change made during the look clears it again
            try:
                if not self.by_id:
                    await self._read_all()
                else:
                    if time.monotonic() - self._full >= FULL_SECONDS and self._reading is None:
                        self._reading = asyncio.create_task(self._read_again())
                    await asyncio.wait_for(self._read_changes(), PATIENCE_SECONDS)
                self._looked = time.monotonic()
            except (PyMongoError, asyncio.TimeoutError) as e:
                if not self.by_id:
                    self._fresh = False
                    raise
                logger.warning("the levels are answered as they were: %s", type(e).__name__)
                self._looked = time.monotonic() + BACK_OFF_SECONDS

    async def _read_again(self):
        try:
            await self._read_all()
        except PyMongoError as e:
            logger.warning("no full look at the levels: %s", type(e).__name__)
            self._full = time.monotonic() - FULL_SECONDS + 600
        finally:
            self._reading = None

    def look_fully(self):
        """The next look is a full one: many levels changed without saying so."""
        self._full = float("-inf")

    async def _read_all(self):
        new = Levels()
        # Where the next look for changes begins: at what is newest now, before the reading.
        for name, field in (("levels", "changed"), ("users", "changed"), (REMOVALS, "at")):
            new._note(name, await db[name].find_one(new._newer(name, field), {field: 1}, sort=[(field, -1)]), field)
        since = new._since
        new._since = dict(since)
        async for user in db.users.find({}, {"_id": 0, "discord_id": 1, "username": 1, "changed": 1}).batch_size(5000):
            new._named(user)
        n = 0
        async for level in db.levels.find({}, FIELDS).batch_size(2000):
            new._put(level)
            n += 1
            if n % 500 == 0:
                await asyncio.sleep(0)      # the other requests go on meanwhile
        new._since = since
        for name in ("by_id", "by_code", "by_gsid", "by_discord", "legal", "names", "_since"):
            setattr(self, name, getattr(new, name))
        self.version += 1
        self._full = time.monotonic()
        self.stale()        # what changed while it read

    def _changes(self, name, field, fields=None):
        """Oldest first: a look that stops half way has then missed only newer ones, and the next one finds them."""
        return db[name].find(self._newer(name, field), fields).sort(field, 1)

    async def _read_changes(self):
        async for user in self._changes("users", "changed", {"_id": 0, "discord_id": 1, "username": 1, "changed": 1}):
            if self._named(user):
                self.version += 1
        async for gone in self._changes(REMOVALS, "at"):
            self._note(REMOVALS, gone, "at")
            if self._drop(gone["_id"]):
                self.version += 1
        async for level in self._changes("levels", "changed", FIELDS):
            if self.by_id.get(level["_id"]) != level:
                self._put(level)
                self.version += 1

    def _newer(self, name, field):
        since = self._since[name]
        return {field: {"$gte": since - OVERLAP if since else datetime(2020, 1, 1, tzinfo=timezone.utc)}}

    def _note(self, name, document, field):
        at = (document or {}).get(field)
        if at is not None:
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            if self._since[name] is None or at > self._since[name]:
                self._since[name] = at

    def _named(self, user) -> bool:
        self._note("users", user, "changed")
        who, name = user.get("discord_id"), user.get("username")
        if who in self.names and self.names[who] == name:
            return False
        self.names[who] = name
        return True

    def _put(self, level):
        _id = level["_id"]
        self._note("levels", level, "changed")
        self._drop(_id)
        self.by_id[_id] = level
        self.by_code.setdefault(level.get("code"), _id)
        if level.get("author_gsid"):
            self.by_gsid.setdefault(level["author_gsid"], set()).add(_id)
        for who in level.get("creators") or []:
            self.by_discord.setdefault(who, set()).add(_id)
        if level.get("tournament_legal") is True and level.get("hidden") is not True:
            self.legal[_id] = None

    def _drop(self, _id) -> bool:
        level = self.by_id.pop(_id, None)
        if level is None:
            return False
        if self.by_code.get(level.get("code")) == _id:
            del self.by_code[level["code"]]
        for index, keys in ((self.by_gsid, [level.get("author_gsid")]), (self.by_discord, level.get("creators") or [])):
            for key in keys:
                index.get(key, set()).discard(_id)
        self.legal.pop(_id, None)
        return True

    # ---- Answers ---------------------------------------------------------------------------------------------------

    def view(self, level: dict) -> dict:
        code, linked = level.get("code"), level.get("creators") or []
        creators = [{"id": who, "username": self.names[who]} for who in dict.fromkeys(linked) if who in self.names]
        named = [n for n in (_fold(c["username"]) for c in creators) if n]
        if not named or (len(named) < len(set(linked)) and _fold(level.get("author_name")) not in named):
            if level.get("author_gsid") is not None:
                name = level.get("author_name")
                creators.append({"id": level["author_gsid"], "username": "Player" if name is None else name})
            elif level.get("author_name") is not None:
                creators.append({"id": None, "username": level["author_name"]})
        out = {field: value for field, value in level.items() if field in SHOWN}
        if out.get("imgur_url") and has_own(level):
            out["imgur_url"] = ""
        out["hidden"] = bool(level.get("hidden"))
        out["under_review"] = bool(level.get("under_review"))
        out["thumbnailUrl"] = f"/levels/{code}/thumbnail" if level.get("thumbnail") is not None else None
        out["imageUrl"] = f"/levels/{code}/image" if level.get("image") is not None else None
        out["creators"] = creators
        return out

    def find(self, code: str) -> dict | None:
        return self.by_id.get(self.by_code.get(code))

    def draw(self, amount: int) -> list:
        """That many different tournament legal levels, each as likely as any other."""
        if self._pool[0] != self.version:
            self._pool = (self.version, list(self.legal))
        pool = self._pool[1]
        return [self.by_id[_id] for _id in random.sample(pool, min(amount, len(pool)))]

    async def whole_list(self, mode: str, legal: bool):
        """(body, gzipped, etag) of a mode's public levels in the order they were posted, which is what the clients take
        for their age: the newest last."""
        kept = self._lists.get((mode, legal))
        if kept is None or kept[0] != self.version:
            async with self._listing:       # one makes it, the others wait for that one
                kept = self._lists.get((mode, legal))
                if kept is None or kept[0] != self.version:
                    kept = self._lists[(mode, legal)] = await self._make_list(mode, legal)
        return kept[1:]

    async def _make_list(self, mode, legal):
        version = self.version
        levels = [level for level in self.by_id.values()
                  if level.get("mode") == mode and level.get("hidden") is not True and (not legal or level.get("tournament_legal") is True)]
        levels.sort(key=lambda level: level["_id"])
        parts = []
        for i in range(0, len(levels), 500):
            parts.extend(json.dumps(self.view(level), ensure_ascii=False, separators=(",", ":")) for level in levels[i:i + 500])
            await asyncio.sleep(0)
        return (version, *await asyncio.to_thread(_packed, parts))

    def only_linked(self) -> list:
        """The levels whose picture is only a link so far."""
        return [level for level in self.by_id.values()
                if link_of(level) and not has_own(level) and level.get("picture_state") != "wrong_author"]

    def counts(self) -> dict:
        """How many levels there are, and how much of them is pictures (GET /health)."""
        out = {}
        for level in self.by_id.values():
            g = out.setdefault("unlisted" if level.get("hidden") else "public", {"levels": 0, "with_picture": 0, "pictures_mb": 0, "thumbnails_mb": 0})
            g["levels"] += 1
            image, thumbnail = level.get("image"), level.get("thumbnail")
            g["with_picture"] += image is not None
            g["pictures_mb"] += (image or {}).get("size", 0)
            g["thumbnails_mb"] += (thumbnail or {}).get("size", 0)
        for g in out.values():
            for field in ("pictures_mb", "thumbnails_mb"):
                g[field] = round(g[field] / 1048576, 1)
        return out


def _packed(parts):
    body = ("[" + ",".join(parts) + "]").encode("utf-8")
    return body, gzip.compress(body, 5, mtime=0), '"%s"' % hashlib.sha1(body).hexdigest()[:20]


levels = Levels()


async def warm():
    """The start's look at everything, so that the first player doesn't wait for it (main.py)."""
    try:
        started = time.monotonic()
        await levels.ready()
        logger.warning("%d levels in memory after %.1f s", len(levels.by_id), time.monotonic() - started)
    except Exception as e:
        logger.warning("no levels at the start: %s", type(e).__name__)
