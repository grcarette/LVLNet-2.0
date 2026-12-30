"""Levels posted by code: a Barnyard player's game fetches the level, LVLNet draws its picture.

Console players can't take an Imgur screenshot, so the Discord bot can post a level by its code instead:

1. The bot asks for it (POST /levels/by-code, API key): a fetch job is queued.
2. Barnyard (CompUCH's client) games that are logged in to LVLNet ask for work now and then
   (POST /fetch-jobs/claim, session). One gets the job and downloads the level in the background with the
   game's own query, which counts no play. It sends the level file back (POST /fetch-jobs/{id}/result).
3. LVLNet draws the level's picture from the file (api/level_render.py), the way the game's Imgur screenshot
   looks, and stores the level with it. The bot follows the job (GET /levels/by-code/{id}) and posts the level.

A job a game took and didn't answer goes back to the queue after LEASE_SECONDS; after MAX_ATTEMPTS games
have failed it, or when nobody took it within QUEUE_MINUTES, it fails with the reason.

Levels uploaded from the game (POST /levels/from-game) bring their file along since Barnyard 1.0.7, so LVLNet
draws them at once (draw_sent). An upload without it (an older Barnyard, UCHMapPacks) gets its picture the way
above: a "picture" job (queue_picture) whose result only adds the picture to the stored level. The level's
picture_state says how it went: "queued", "done", "failed" (not drawable, such as a stage other than Blank Level,
or no game fetched it), "no_room" (LVLNet's storage was nearly full) or "wrong_author" (the game says someone else
made the level than the player who uploaded it).
A public level from the game waits for its forum post (forum_pending) until its picture is done or failed:
the bot posts it then (cogs/forum_queue.py), and never a level whose author doesn't match.
The game gives a file it already has the code it had before, whoever made it, so an uploader isn't always the
author. For a level that came with its file another player's game looks that up later, and whether the file is the
one the game has (a "check" job); nothing waits for it. A level that isn't its uploader's is hidden and loses its
picture, forum post and creator; one with another file is drawn again from the game's.
"""
import asyncio
import base64
import binascii
import hashlib
import io
import re
import zlib
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from bson import Binary, ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from PIL import Image
from pydantic import BaseModel

from .. import forum, level_render, level_store, pictures, storage
from ..auth import require_session
from ..catalog import levels
from ..db import db
from ..links import someone_elses
from ..memo import Memo
from ..utils import PICTURES_LIMIT, caller, limiter, require_api_key
from .packs import THUMBNAIL_BOUNDS, ensure_account, update_display_name

router = APIRouter(tags=["fetch"])

VALID_MODES = ("party", "challenge")
LEASE_SECONDS = 90
MAX_ATTEMPTS = 3
QUEUE_MINUTES = 15
IDLE_RETRY_SECONDS = 60      # how long a game waits before asking again when there's no work
BUSY_RETRY_SECONDS = 5       # ... and right after it finished one
SENT_MAX_BYTES = 2 * 1024 * 1024     # the gzipped level file that comes with an upload (Barnyard's requests stop at 1 MB)
NAME_MAX = 100
CODE_RE = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{4}$")

# Every open game asks for work once a minute, and there hardly ever is any: that there is none is remembered until a
# job is queued. (Every job is queued here.)
_no_work = Memo(120, 1)


async def _queue(job: dict):
    """A new job. Its _id."""
    _id = (await db.level_fetch_jobs.insert_one(job)).inserted_id
    _no_work.drop("jobs")
    return _id


async def _change_level(query: dict, change: dict):
    result = await level_store.update(db, query, change)
    levels.stale()
    return result


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize_code(code: str) -> Optional[str]:
    c = (code or "").strip().upper().replace(" ", "")
    if not CODE_RE.match(c):
        return None
    c = c.replace("-", "")
    return c[:4] + "-" + c[4:]


class CodeLevelRequest(BaseModel):
    code: str
    mode: str
    creators: List[int]          # Discord IDs, as POST /levels/ takes them
    hidden: bool = False


class FetchResult(BaseModel):
    ok: bool
    error: str = ""
    permanent: bool = False      # the game said the level can't be had (archived, not a stage): don't retry
    xml: str = ""
    xml_gzip: str = ""           # the same, gzipped and base64ed (what Barnyard sends: its requests stop at 1 MB)
    name: str = ""
    level_type: str = ""
    author_gsid: str = ""
    author_name: str = ""


def _job_view(job: dict) -> dict:
    out = {
        "job_id": str(job["_id"]),
        "code": job["code"],
        "state": job["state"],
        "attempts": job.get("attempts", 0),
        "error": job.get("error", ""),
    }
    if job["state"] == "done":
        out["level"] = job.get("level", {})
    return out


async def _expire(job: dict) -> dict:
    """A queued job nobody took within QUEUE_MINUTES fails (looked at when it's read or claimed)."""
    if job["state"] in ("queued", "fetching") and _aware(job["requested_at"]) < _now() - timedelta(minutes=QUEUE_MINUTES):
        why = job.get("last_error") or "no Barnyard player was online to fetch it; try again later"
        res = await db.level_fetch_jobs.update_one(
            {"_id": job["_id"], "state": job["state"]},
            {"$set": {"state": "failed", "error": why, "updated_at": _now()}},
        )
        if res.modified_count:
            await _picture_failed(job, why)
        job = dict(job, state="failed", error=why)
    return job


async def _picture_failed(job: dict, why: str):
    """A picture job ended without a picture: the level says so, and its forum post (if it waits) goes ahead
    without one."""
    if job.get("kind") != "picture":
        return
    await _change_level({"code": job["code"], "picture_state": "queued"}, {"$set": {"picture_state": "failed", "picture_error": why[:300]}})


async def queue_picture(code: str) -> bool:
    """Have a Barnyard game fetch a level uploaded from the game, so LVLNet can draw its picture. False when
    this server can't draw pictures (no render kit) or has no room left for them (storage.py; picture_state
    "no_room"). The level is marked picture_state "queued"."""
    if not level_render.available() or not await storage.room_for_pictures():
        state = "no_room" if level_render.available() else "none"
        await _change_level({"code": code}, {"$set": {"picture_state": state}})
        return False
    if not await db.level_fetch_jobs.find_one({"code": code, "kind": "picture", "state": {"$in": ["queued", "fetching"]}}):
        now = _now()
        await _queue({
            "code": code, "kind": "picture", "state": "queued", "requested_at": now, "updated_at": now,
            "attempts": 0, "tried_by": [], "error": "",
        })
    await _change_level({"code": code}, {"$set": {"picture_state": "queued"}, "$unset": {"picture_error": ""}})
    return True


_drawing = set()      # the drawings under way: a task nobody holds may be dropped half way


async def draw_sent(code: str, gsid: str, packed: bytes) -> bool:
    """Draw a level from the file its uploader's game sent along, in the background: the upload doesn't wait for it.
    There is a job for it, as if that game had taken one: when this server stops half way or can't read the file, the
    job goes on to another game after its lease. False when LVLNet draws nothing now (queue_picture says why)."""
    if not level_render.available() or not await storage.room_for_pictures():
        return False
    now = _now()
    mine = {
        "state": "fetching", "claimed_by": gsid, "lease_until": now + timedelta(seconds=LEASE_SECONDS),
        "requested_at": now, "updated_at": now, "attempts": 1, "tried_by": [gsid], "error": "",
    }
    # An earlier upload of it may still be waiting for a game: this file is quicker.
    job = await db.level_fetch_jobs.find_one_and_update(
        {"code": code, "kind": "picture", "state": "queued"}, {"$set": mine}, return_document=True)
    if job is None:
        if await db.level_fetch_jobs.find_one({"code": code, "kind": "picture", "state": "fetching"}, {"_id": 1}):
            return True      # a game is sending it right now
        job = {"code": code, "kind": "picture", **mine}
        job["_id"] = await _queue(job)
    await _change_level({"code": code}, {"$set": {"picture_state": "queued"}, "$unset": {"picture_error": ""}})
    task = asyncio.create_task(_draw_sent(job, packed))
    _drawing.add(task)
    task.add_done_callback(_drawing.discard)
    return True


async def _draw_sent(job: dict, packed: bytes):
    try:
        text = await asyncio.to_thread(_unpacked, packed)
        root = await asyncio.to_thread(level_render.parse_level, text)
        if level_render.scene_of(root) in level_render.DRAWN_SCENES:
            await _store_picture(job, await level_render.draw(root), job["claimed_by"])
        else:
            await _fail_attempt(job, _not_drawn(root), True)
        now = _now()
        await _queue({      # is it their level, and this its file? Another player's game must say so
            "code": job["code"], "kind": "check", "file": _digest(text), "state": "queued", "requested_at": now,
            "updated_at": now, "attempts": 0, "tried_by": [job["claimed_by"]], "error": "",
        })
    except Exception as e:      # the file can't be read or drawn: a game fetches the level as the game has it
        print(f"[from-game] {job['code']} couldn't be drawn from its upload: {type(e).__name__}: {e}")
        await _fail_attempt(job, "the level file sent with the upload couldn't be drawn", False)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# The bot's side (API key)
# --------------------------------------------------------------------------- #

@router.post("/levels/by-code", dependencies=[Depends(require_api_key)], status_code=202)
@limiter.limit("30/minute")
async def request_level_by_code(request: Request, body: CodeLevelRequest):
    code = normalize_code(body.code)
    if code is None:
        raise HTTPException(400, "That isn't a level code (XXXX-XXXX)")
    mode = body.mode.strip().lower()
    if mode not in VALID_MODES:
        raise HTTPException(400, f"mode must be one of {VALID_MODES}")
    if not body.creators:
        raise HTTPException(400, "creators must name at least one Discord ID")
    if not level_render.available():
        raise HTTPException(503, "Posting by code isn't set up on this server yet")
    if not await storage.room_for_pictures():
        raise HTTPException(503, "LVLNet's storage is nearly full, so it takes no new pictures right now")

    existing = await db.levels.find_one({"code": code}, {"hidden": 1, "creators": 1})
    if existing and not (existing.get("hidden") and not body.hidden and any(c in existing.get("creators", []) for c in body.creators)):
        raise HTTPException(409, "A level with that code already exists")

    open_job = await db.level_fetch_jobs.find_one({"code": code, "kind": None, "state": {"$in": ["queued", "fetching"]}})
    if open_job:
        open_job = await _expire(open_job)
        if open_job["state"] != "failed":
            return _job_view(open_job)

    now = _now()
    job = {
        "code": code,
        "state": "queued",
        "mode": mode,
        "creators": list(body.creators),
        "hidden": bool(body.hidden),
        "requested_at": now,
        "updated_at": now,
        "attempts": 0,
        "tried_by": [],
        "error": "",
    }
    job["_id"] = await _queue(job)
    return _job_view(job)


@router.get("/levels/by-code/{job_id}", dependencies=[Depends(require_api_key)])
@limiter.limit("120/minute")
async def level_by_code_status(request: Request, job_id: str):
    try:
        oid = ObjectId(job_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "No such job")
    job = await db.level_fetch_jobs.find_one({"_id": oid})
    if not job:
        raise HTTPException(404, "No such job")
    return _job_view(await _expire(job))


@router.get("/levels/{code}/image")
@limiter.limit(PICTURES_LIMIT, key_func=caller)
async def get_level_image(request: Request, code: str):
    """A level's full picture (JPEG, up to 2048 px a side). 404 while it only has an Imgur link."""
    await levels.ready()
    level = levels.find(code)
    picture = await pictures.load(db, code, "image") if level and level.get("image") else None
    if picture is None:
        raise HTTPException(404, "Image not found")
    return picture_response(request, picture, 86400)


def picture_response(request: Request, picture, seconds: int) -> Response:
    """A stored picture (pictures.load), which a browser may keep for `seconds`; asking again then costs no picture
    when it is still the same."""
    data, content_type, etag = picture
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": f"public, max-age={seconds}", "ETag": etag}
    if request.headers.get("If-None-Match") in (etag, f"W/{etag}"):
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)


# --------------------------------------------------------------------------- #
# The games' side (session)
# --------------------------------------------------------------------------- #

@router.post("/fetch-jobs/claim")
@limiter.limit("120/minute")
async def claim_fetch_job(request: Request, gsid: str = Depends(require_session)):
    """One job for this game, or none and when to ask again."""
    if _no_work.get("jobs"):
        return {"job": None, "retry_after": IDLE_RETRY_SECONDS}
    mark = _no_work.mark
    if not await db.level_fetch_jobs.find_one({"state": {"$in": ["queued", "fetching"]}}, {"_id": 1}):
        _no_work.put("jobs", True, mark)
        return {"job": None, "retry_after": IDLE_RETRY_SECONDS}
    now = _now()
    # Old queued jobs fail first, so a game never fetches a level nobody waits for any more.
    stale = db.level_fetch_jobs.find({"state": {"$in": ["queued", "fetching"]}, "requested_at": {"$lt": now - timedelta(minutes=QUEUE_MINUTES)}})
    async for job in stale:
        await _expire(job)
    for kind in ({"$ne": "check"}, "check"):      # what somebody waits for goes first
        job = await db.level_fetch_jobs.find_one_and_update(
            {
                "$or": [
                    {"state": "queued"},
                    {"state": "fetching", "lease_until": {"$lt": now}},
                ],
                "kind": kind,
                "tried_by": {"$ne": gsid},
                "attempts": {"$lt": MAX_ATTEMPTS},
            },
            {
                "$set": {"state": "fetching", "claimed_by": gsid, "lease_until": now + timedelta(seconds=LEASE_SECONDS), "updated_at": now},
                "$inc": {"attempts": 1},
                "$push": {"tried_by": gsid},
            },
            sort=[("requested_at", 1)],
            return_document=True,
        )
        if job:
            break
    if not job:
        return {"job": None, "retry_after": IDLE_RETRY_SECONDS}
    return {"job": {"job_id": str(job["_id"]), "code": job["code"], "lease_seconds": LEASE_SECONDS}, "retry_after": BUSY_RETRY_SECONDS}


def _thumbnail(jpeg: bytes) -> dict:
    """The stored thumbnail, as POST /levels/from-game makes them: within THUMBNAIL_BOUNDS, small (storage.py)."""
    with Image.open(io.BytesIO(jpeg)) as img:
        img = img.convert("RGB")
        img.thumbnail(THUMBNAIL_BOUNDS)
        return storage.encode_thumbnail(img)


def _level_text(body: FetchResult) -> str:
    """The level's XML from xml or xml_gzip."""
    if not body.xml_gzip:
        return body.xml
    try:
        packed = base64.b64decode(body.xml_gzip, validate=True)
    except (binascii.Error, ValueError):
        raise level_render.RenderRefused("the level file couldn't be read")
    return _unpacked(packed)


def _unpacked(packed: bytes) -> str:
    """The gzipped level file as text; one that grows past the size cap is refused, not inflated."""
    try:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = d.decompress(packed, level_render.MAX_XML_BYTES + 1)
    except (zlib.error, ValueError):
        raise level_render.RenderRefused("the level file couldn't be read")
    if len(raw) > level_render.MAX_XML_BYTES or d.unconsumed_tail:
        raise level_render.RenderRefused("the level file is too big")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise level_render.RenderRefused("the level file couldn't be read")


def _not_drawn(root) -> str:
    return ("only Blank Level levels can be pictured so far (this one is built on %s): post it with an Imgur link instead"
            % (level_render.scene_of(root) or "an unknown stage"))


async def _store_picture(job: dict, jpeg: bytes, by: str, thumbnail: bool = False):
    """The picture of a level uploaded from the game is drawn: the level gets it, and a thumbnail if it has none
    (thumbnail: even if it has one)."""
    code = job["code"]
    level = await db.levels.find_one({"code": code}, {"thumbnail.content_type": 1})
    if level:
        update = {"image": await pictures.store(db, code, "image", {"data": Binary(jpeg), "content_type": "image/jpeg"}), "picture_state": "done"}
        if thumbnail or not level.get("thumbnail"):
            update["thumbnail"] = await pictures.store(db, code, "thumbnail", _thumbnail(jpeg))
        found = await _change_level({"code": code}, {"$set": update, "$unset": {"picture_error": ""}})
        if not found.matched_count:      # deleted meanwhile
            await pictures.drop(db, code)
    await db.level_fetch_jobs.update_one(
        {"_id": job["_id"]},
        {"$set": {"state": "done", "error": "", "fetched_by": by, "updated_at": _now(), "lease_until": None}},
    )


def _same_file(job: dict, body: FetchResult) -> bool:
    """A check: whether the uploader sent the file the game has. An answer without a readable file says nothing."""
    try:
        text = _level_text(body)
    except level_render.RenderRefused:
        return True
    return not text or _digest(text) == job.get("file")


async def _not_theirs(job: dict, level: dict) -> str:
    """The game says someone else made this level than the player who uploaded it (see the header)."""
    why = "the game says another player made this level than the one who uploaded it"
    await db.level_fetch_jobs.update_one({"_id": job["_id"]}, {"$set": {"state": "failed", "error": why, "updated_at": _now(), "lease_until": None}})
    await _change_level({"code": job["code"]}, {
        "$set": {"picture_state": "wrong_author", "picture_error": why, "forum_pending": False, "hidden": True, "creators": []},
        "$unset": {"image": "", **{f: "" for f in forum.POST_FIELDS}},
    })
    await pictures.drop(db, job["code"], "image")
    await forum.take_down(level, "wrong_author")
    return why


async def _fail_attempt(job: dict, why: str, permanent: bool):
    """This game's try failed: the job goes back to the queue, or fails when it can't be had or every try is used."""
    done = permanent or job.get("attempts", 0) >= MAX_ATTEMPTS
    await db.level_fetch_jobs.update_one(
        {"_id": job["_id"], "state": "fetching", "claimed_by": job.get("claimed_by")},      # still that game's
        {"$set": {
            "state": "failed" if done else "queued",
            "error": why if done else "",
            "last_error": why,
            "lease_until": None,
            "updated_at": _now(),
        }},
    )
    if done:
        await _picture_failed(job, why)


@router.post("/fetch-jobs/{job_id}/result")
@limiter.limit("30/minute")
async def fetch_job_result(request: Request, job_id: str, body: FetchResult, gsid: str = Depends(require_session)):
    try:
        oid = ObjectId(job_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "No such job")
    job = await db.level_fetch_jobs.find_one({"_id": oid})
    if not job:
        raise HTTPException(404, "No such job")
    if job["state"] != "fetching" or job.get("claimed_by") != gsid:
        # Its lease ran out and another game has it, or it's finished: this answer is late.
        raise HTTPException(409, "This job isn't yours any more")

    if not body.ok:
        await _fail_attempt(job, (body.error or "the game couldn't fetch the level")[:300], body.permanent)
        return {"state": "noted"}

    other_file = False
    if job.get("kind") in ("picture", "check"):
        level = await db.levels.find_one({"code": job["code"]}, {"image": 0, "thumbnail": 0})
        if level and await someone_elses((body.author_gsid or "").strip(), level.get("author_gsid")):
            return {"state": "failed", "error": await _not_theirs(job, level)}
        if not level or (job["kind"] == "check" and _same_file(job, body)):      # removed meanwhile, or all is well
            await db.level_fetch_jobs.update_one({"_id": job["_id"]}, {"$set": {"state": "done", "error": "", "updated_at": _now(), "lease_until": None}})
            return {"state": "done"}
        if job["kind"] == "check":      # what was drawn from the other file goes, and the game's is drawn, as for a picture job
            job["kind"], other_file = "picture", True
            await db.level_fetch_jobs.update_one({"_id": job["_id"]}, {"$set": {"kind": "picture"}})
            await _change_level({"code": job["code"]}, {"$set": {"picture_state": "queued"}, "$unset": {"image": ""}})
            await pictures.drop(db, job["code"], "image")

    try:
        root = level_render.parse_level(_level_text(body))
        if level_render.scene_of(root) not in level_render.DRAWN_SCENES:
            raise level_render.RenderRefused(_not_drawn(root))
        jpeg = await level_render.draw(root)
    except level_render.RenderRefused as e:
        await _fail_attempt(job, str(e), True)
        return {"state": "failed", "error": str(e)}
    except Exception as e:  # a renderer fault: the next game won't do better, so fail it now
        await _fail_attempt(job, "the level's picture couldn't be drawn", True)
        print(f"[by-code] render failed for {job['code']}: {type(e).__name__}: {e}")
        return {"state": "failed", "error": "the level's picture couldn't be drawn"}

    if job.get("kind") == "picture":
        await _store_picture(job, jpeg, gsid, thumbnail=other_file)
        return {"state": "done"}

    name = (body.name or "").strip()[:NAME_MAX] or job["code"]
    author_gsid = (body.author_gsid or "").strip()
    author_name = (body.author_name or "").strip()[:40]
    image = {"data": Binary(jpeg), "content_type": "image/jpeg"}
    thumb = _thumbnail(jpeg)
    if author_gsid:
        await ensure_account(author_gsid)
        if author_name:
            await update_display_name(author_gsid, author_name)

    code = job["code"]
    existing = await db.levels.find_one({"code": code}, {"image": 0, "thumbnail": 0})
    if existing:
        if existing.get("hidden") and not job["hidden"] and any(c in existing.get("creators", []) for c in job["creators"]):
            update = {"name": name, "creators": job["creators"], "mode": job["mode"], "hidden": False, "source": "code"}
            update["image"] = await pictures.store(db, code, "image", image)
            update["thumbnail"] = await pictures.store(db, code, "thumbnail", thumb)
            await _change_level({"code": code}, {"$set": update})
            created, unhidden = False, True
        else:
            await _fail_attempt(job, "A level with that code already exists", True)
            return {"state": "failed", "error": "A level with that code already exists"}
    else:
        doc = {
            "code": code,
            "name": name,
            "mode": job["mode"],
            "imgur_url": "",              # no Imgur post: the picture is stored (GET /levels/{code}/image)
            "creators": job["creators"],
            "tournament_legal": False,
            "hidden": job["hidden"],
            "thumbnail": await pictures.store(db, code, "thumbnail", thumb),
            "image": await pictures.store(db, code, "image", image),
            "source": "code",
        }
        if author_gsid:
            doc["author_gsid"] = author_gsid
            doc["author_name"] = author_name
        await level_store.insert(db, doc)
        levels.stale()
        created, unhidden = True, False

    level = {
        "code": code, "name": name, "mode": job["mode"], "creators": job["creators"], "hidden": job["hidden"],
        "imgur_url": "", "image_path": f"/levels/{code}/image", "created": created, "unhidden": unhidden,
        "tournament_legal": False, "author_name": author_name,
    }
    await db.level_fetch_jobs.update_one(
        {"_id": job["_id"]},
        {"$set": {"state": "done", "error": "", "level": level, "fetched_by": gsid, "updated_at": _now(), "lease_until": None}},
    )
    return {"state": "done"}
