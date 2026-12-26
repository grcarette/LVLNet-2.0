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

Levels uploaded from the game (POST /levels/from-game) get their picture the same way: a "picture" job
(queue_picture) whose result only adds the picture to the stored level. The level's picture_state says how
it went: "queued", "done", "failed" (not drawable, such as a stage other than Blank Level, or no game
fetched it), "no_room" (LVLNet's storage was nearly full) or "wrong_author" (the game says someone else made
the level than the player who uploaded it).
A public level from the game waits for its forum post (forum_pending) until its picture is done or failed:
the bot posts it then (cogs/forum_queue.py), and never a level whose author doesn't match.
"""
import base64
import binascii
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

from .. import level_render, storage
from ..auth import require_session
from ..db import db
from ..utils import limiter, require_api_key
from .packs import THUMBNAIL_BOUNDS, ensure_account, update_display_name

router = APIRouter(tags=["fetch"])

VALID_MODES = ("party", "challenge")
LEASE_SECONDS = 90
MAX_ATTEMPTS = 3
QUEUE_MINUTES = 15
IDLE_RETRY_SECONDS = 60      # how long a game waits before asking again when there's no work
BUSY_RETRY_SECONDS = 5       # ... and right after it finished one
NAME_MAX = 100
CODE_RE = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{4}$")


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


async def _picture_failed(job: dict, why: str, state: str = "failed"):
    """A picture job ended without a picture: the level says so, and its forum post (if it waits) goes ahead
    without one, unless the author doesn't match (then there is no post)."""
    if job.get("kind") != "picture":
        return
    update = {"picture_state": state, "picture_error": why[:300]}
    if state == "wrong_author":
        update["forum_pending"] = False
    await db.levels.update_one({"code": job["code"], "picture_state": "queued"}, {"$set": update})


async def queue_picture(code: str) -> bool:
    """Have a Barnyard game fetch a level uploaded from the game, so LVLNet can draw its picture. False when
    this server can't draw pictures (no render kit) or has no room left for them (storage.py; picture_state
    "no_room"). The level is marked picture_state "queued"."""
    if not level_render.available() or not await storage.room_for_pictures():
        state = "no_room" if level_render.available() else "none"
        await db.levels.update_one({"code": code}, {"$set": {"picture_state": state}})
        return False
    if not await db.level_fetch_jobs.find_one({"code": code, "kind": "picture", "state": {"$in": ["queued", "fetching"]}}):
        now = _now()
        await db.level_fetch_jobs.insert_one({
            "code": code, "kind": "picture", "state": "queued", "requested_at": now, "updated_at": now,
            "attempts": 0, "tried_by": [], "error": "",
        })
    await db.levels.update_one({"code": code}, {"$set": {"picture_state": "queued"}, "$unset": {"picture_error": ""}})
    return True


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

    open_job = await db.level_fetch_jobs.find_one({"code": code, "kind": {"$ne": "picture"}, "state": {"$in": ["queued", "fetching"]}})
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
    res = await db.level_fetch_jobs.insert_one(job)
    job["_id"] = res.inserted_id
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
@limiter.limit("120/minute")
async def get_level_image(request: Request, code: str):
    """A code-posted level's full picture (JPEG, up to 2048 px a side). Imgur levels have none: 404."""
    level = await db.levels.find_one({"code": code}, {"_id": 0, "image": 1})
    if not level or not level.get("image"):
        raise HTTPException(404, "Image not found")
    image = level["image"]
    return Response(
        content=bytes(image["data"]),
        media_type=image.get("content_type", "image/jpeg"),
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=86400"},
    )


# --------------------------------------------------------------------------- #
# The games' side (session)
# --------------------------------------------------------------------------- #

@router.post("/fetch-jobs/claim")
@limiter.limit("120/minute")
async def claim_fetch_job(request: Request, gsid: str = Depends(require_session)):
    """One job for this game, or none and when to ask again."""
    now = _now()
    # Old queued jobs fail first, so a game never fetches a level nobody waits for any more.
    stale = db.level_fetch_jobs.find({"state": {"$in": ["queued", "fetching"]}, "requested_at": {"$lt": now - timedelta(minutes=QUEUE_MINUTES)}})
    async for job in stale:
        await _expire(job)
    job = await db.level_fetch_jobs.find_one_and_update(
        {
            "$or": [
                {"state": "queued"},
                {"state": "fetching", "lease_until": {"$lt": now}},
            ],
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
    """The level's XML from xml or xml_gzip; a gzip that grows past the size cap is refused, not inflated."""
    if not body.xml_gzip:
        return body.xml
    try:
        packed = base64.b64decode(body.xml_gzip, validate=True)
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = d.decompress(packed, level_render.MAX_XML_BYTES + 1)
    except (binascii.Error, zlib.error, ValueError):
        raise level_render.RenderRefused("the level file couldn't be read")
    if len(raw) > level_render.MAX_XML_BYTES or d.unconsumed_tail:
        raise level_render.RenderRefused("the level file is too big")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise level_render.RenderRefused("the level file couldn't be read")


async def _fail_attempt(job: dict, why: str, permanent: bool):
    """This game's try failed: the job goes back to the queue, or fails when it can't be had or every try is used."""
    done = permanent or job.get("attempts", 0) >= MAX_ATTEMPTS
    await db.level_fetch_jobs.update_one(
        {"_id": job["_id"]},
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

    if job.get("kind") == "picture":
        level = await db.levels.find_one({"code": job["code"]}, {"author_gsid": 1})
        if not level:   # removed meanwhile: nothing to draw for
            await db.level_fetch_jobs.update_one({"_id": job["_id"]}, {"$set": {"state": "done", "error": "", "updated_at": _now(), "lease_until": None}})
            return {"state": "done"}
        fetched_author = (body.author_gsid or "").strip()
        if fetched_author and level.get("author_gsid") and fetched_author != level["author_gsid"]:
            why = "the game says another player made this level than the one who uploaded it"
            await db.level_fetch_jobs.update_one({"_id": job["_id"]}, {"$set": {"state": "failed", "error": why, "updated_at": _now(), "lease_until": None}})
            await _picture_failed(job, why, "wrong_author")
            return {"state": "failed", "error": why}

    try:
        root = level_render.parse_level(_level_text(body))
        if level_render.scene_of(root) not in level_render.DRAWN_SCENES:
            raise level_render.RenderRefused(
                "only Blank Level levels can be pictured so far (this one is built on %s): post it with an Imgur link instead"
                % (level_render.scene_of(root) or "an unknown stage"))
        jpeg = await level_render.draw(root)
    except level_render.RenderRefused as e:
        await _fail_attempt(job, str(e), True)
        return {"state": "failed", "error": str(e)}
    except Exception as e:  # a renderer fault: the next game won't do better, so fail it now
        await _fail_attempt(job, "the level's picture couldn't be drawn", True)
        print(f"[by-code] render failed for {job['code']}: {type(e).__name__}: {e}")
        return {"state": "failed", "error": "the level's picture couldn't be drawn"}

    if job.get("kind") == "picture":
        update = {"image": {"data": Binary(jpeg), "content_type": "image/jpeg"}, "picture_state": "done"}
        await db.levels.update_one({"code": job["code"]}, {"$set": update, "$unset": {"picture_error": ""}})
        await db.levels.update_one({"code": job["code"], "thumbnail": None}, {"$set": {"thumbnail": _thumbnail(jpeg)}})
        await db.level_fetch_jobs.update_one(
            {"_id": job["_id"]},
            {"$set": {"state": "done", "error": "", "fetched_by": gsid, "updated_at": _now(), "lease_until": None}},
        )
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
    existing = await db.levels.find_one({"code": code})
    if existing:
        if existing.get("hidden") and not job["hidden"] and any(c in existing.get("creators", []) for c in job["creators"]):
            update = {"name": name, "creators": job["creators"], "mode": job["mode"], "hidden": False, "image": image, "thumbnail": thumb, "source": "code"}
            await db.levels.update_one({"code": code}, {"$set": update})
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
            "thumbnail": thumb,
            "image": image,
            "source": "code",
        }
        if author_gsid:
            doc["author_gsid"] = author_gsid
            doc["author_name"] = author_name
        await db.levels.insert_one(doc)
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
