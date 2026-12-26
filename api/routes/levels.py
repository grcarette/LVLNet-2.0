from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    Body,
    Depends,
    Form,
    File,
    UploadFile,
    Response,
)
from typing import List, Optional

from .. import forum
from ..auth import enforce_gsid, require_session
from ..db import db
from ..imgur import get_imgur_data
from ..level_projection import creator_lookup_stages
from ..links import linked_discord, name_creator
from api.models.level import LevelCreateRequest
from api.utils import limiter, require_api_key, has_api_key
from api.models.level import (
    LevelCreateRequest, LegalityUpdateRequest, ReviewUpdateRequest, HiddenLevelRequest,
    CreatorLevelsRequest, ListingRequest,
)
from bson import ObjectId
from datetime import datetime, timezone
# ensure_account / _process_thumbnail live in the packs router. Importing them
# here is safe (packs does not import levels, so there is no cycle) and reuses
# the exact same account-seeding and thumbnail validate/downscale/PNG pipeline.
from .packs import ensure_account, _process_thumbnail, update_display_name
from .fetch import SENT_MAX_BYTES, draw_sent, queue_picture

router = APIRouter(prefix="/levels", tags=["levels"])

VALID_MODES = ("party", "challenge")


def _is_valid_level_code(code: str) -> bool:
    return len(code) == 9 and code[4] == "-"


# --------------------------------------------------------------------------- #
# Reads. All share the same creator/thumbnail projection; only the $match in
# front differs. The discovery endpoints (batch / list / random) keep excluding
# hidden levels exactly as before.
# --------------------------------------------------------------------------- #

@router.post("/batch")
@limiter.limit("60/minute")
async def get_levels_from_list(
    request: Request,
    codes: List[str] = Body(...),
    trusted: bool = Depends(has_api_key),
):
    # Hidden levels are excluded from this discovery-style batch lookup, unless
    # the caller holds the API key: compuch.gg reads a tournament's secret
    # stagelist this way (its organizers' hidden uploads, POST /levels/hidden,
    # and the bot's Hidden Upload). Pack playback that must include hidden
    # levels uses the pack-scoped resolver GET /packs/{packId}/levels instead.
    match = {"code": {"$in": codes}}
    if not trusted:
        match["hidden"] = {"$ne": True}
    pipeline = [
        {"$match": match},
        *creator_lookup_stages(),
    ]
    return await db.levels.aggregate(pipeline).to_list(length=len(codes))


@router.get("/by-user/{gsid}")
@limiter.limit("60/minute")
async def get_levels_by_user(request: Request, gsid: str):
    """All levels authored by a given gsid, INCLUDING hidden (unlisted) ones.

    This is the owner's own view of their uploads (e.g. the in-game "my levels"
    list, and resolving the codes inside their own draft packs). Hidden gates
    discovery for *other* people, not the author seeing their own content.

    Per the project trust model the gsid is client-asserted and forgeable; this
    endpoint is keyed on it by convention, the same stance already taken for
    votes and time submissions.
    """
    gsid = gsid.strip()
    if not gsid:
        raise HTTPException(400, "gsid is required")
    pipeline = [
        {"$match": {"author_gsid": gsid}},
        *creator_lookup_stages(),
    ]
    return await db.levels.aggregate(pipeline).to_list(length=None)


MAX_FOLLOWED_IDS = 500
MAX_CREATOR_LEVELS = 200


@router.post("/by-creators", dependencies=[Depends(require_api_key)])
@limiter.limit("120/minute")
async def get_levels_by_creators(request: Request, body: CreatorLevelsRequest):
    """The newest listed levels by any of these creators: compuch.gg's follows feed (a player's
    followed creators, each by their gsid for game uploads and their Discord ID for bot uploads).

    Levels carry no date of their own, so `created` is the document's ObjectId time: when LVLNet
    first stored the level. Hidden levels are left out, as in every discovery read. Newest first;
    `since` (exclusive) keeps only later ones. Behind the API key: the site asks for its players."""
    gsids = [g.strip() for g in body.gsids if g and g.strip()]
    discord_ids = list(body.discord_ids)
    if len(gsids) + len(discord_ids) > MAX_FOLLOWED_IDS:
        raise HTTPException(400, f"at most {MAX_FOLLOWED_IDS} creator ids")
    limit = max(1, min(body.limit, MAX_CREATOR_LEVELS))
    who = []
    if gsids:
        who.append({"author_gsid": {"$in": gsids}})
    if discord_ids:
        who.append({"creators": {"$in": discord_ids}})
    if not who:
        return []
    match = {"hidden": {"$ne": True}, "$or": who}
    if body.since is not None:
        since = body.since if body.since.tzinfo else body.since.replace(tzinfo=timezone.utc)
        match["_id"] = {"$gt": ObjectId.from_datetime(since)}
    found = await db.levels.find(match, {"_id": 1, "code": 1, "author_gsid": 1, "author_name": 1, "creators": 1}).sort("_id", -1).limit(limit).to_list(length=limit)
    if not found:
        return []
    created = {d["code"]: d["_id"].generation_time.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") for d in found}
    rows = await db.levels.aggregate([
        {"$match": {"code": {"$in": list(created)}}},
        *creator_lookup_stages(),
    ]).to_list(length=len(created))
    asked = set(gsids) | set(discord_ids)
    by_code = {d["code"]: d for d in found}
    for r in rows:
        r["created"] = created.get(r["code"])
        # Shown under its Discord name, but asked for by its game account (or the other way round): that one is named
        # too, so the caller finds who it asked for.
        if not any(c["id"] in asked for c in r["creators"]):
            by = by_code[r["code"]]
            who = next((i for i in (by.get("author_gsid"), *(by.get("creators") or [])) if i in asked), None)
            r["creators"].append({"id": who, "username": by.get("author_name") or "Player"})
    rows.sort(key=lambda r: r["created"] or "", reverse=True)
    return rows


@router.get("/{code}")
@limiter.limit("120/minute")
async def get_level(request: Request, code: str):
    pipeline = [
        {"$match": {"code": code}},
        *creator_lookup_stages(),
    ]
    results = await db.levels.aggregate(pipeline).to_list(length=1)
    if not results:
        raise HTTPException(404, "Level not found")
    return results[0]

@router.patch("/{code}/legality", dependencies=[Depends(require_api_key)])
@limiter.limit("30/minute")
async def set_level_legality(
    request: Request, code: str, body: LegalityUpdateRequest
):
    """Set the tournament legality of a single level.

    Legality is a party-mode concept (the bot's set_tourney_legality only ever
    touches party levels), so a non-party level is rejected rather than silently
    no-op'd. Idempotent: setting the value it already has is a 200, not an error.
    Requires the API key — this is a privileged write like create/update."""
    level = await db.levels.find_one({"code": code}, {"_id": 0, "mode": 1})
    if not level:
        raise HTTPException(404, "Level not found")
    if level.get("mode") != "party":
        raise HTTPException(400, "Only party levels have tournament legality")

    await db.levels.update_one(
        {"code": code},
        {"$set": {"tournament_legal": body.tournament_legal}},
    )
    return {"code": code, "tournament_legal": body.tournament_legal}


@router.patch("/{code}/review", dependencies=[Depends(require_api_key)])
@limiter.limit("30/minute")
async def set_level_review(
    request: Request, code: str, body: ReviewUpdateRequest
):
    """Flag a level as under review (or clear the flag).

    Sets the `under_review` boolean on the level document — added on first use,
    so documents that were never reviewed simply lack the field (the read
    projection reports those as false). Idempotent, and privileged like the
    legality write: the review tool holds the API key server-side."""
    level = await db.levels.find_one({"code": code}, {"_id": 0, "code": 1})
    if not level:
        raise HTTPException(404, "Level not found")

    await db.levels.update_one(
        {"code": code},
        {"$set": {"under_review": body.under_review}},
    )
    return {"code": code, "under_review": body.under_review}


@router.get("/{code}/thumbnail")
@limiter.limit("120/minute")
async def get_level_thumbnail(request: Request, code: str):
    """Serve a game-created level's stored thumbnail. Imgur-sourced levels have no
    stored thumbnail (they use `imgur_url`); those return 404 here."""
    level = await db.levels.find_one({"code": code}, {"_id": 0, "thumbnail": 1})
    if not level or not level.get("thumbnail"):
        raise HTTPException(404, "Thumbnail not found")
    thumb = level["thumbnail"]
    return Response(
        content=bytes(thumb["data"]),
        media_type=thumb.get("content_type", "image/png"),
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/random/{amount}")
@limiter.limit("120/minute")
async def get_random_levels(request: Request, amount: int):
    amount = max(1, min(amount, 5))
    pipeline = [
        {"$match": {"tournament_legal": True, "hidden": {"$ne": True}}},
        {"$sample": {"size": amount}},
        *creator_lookup_stages(),
    ]
    return await db.levels.aggregate(pipeline).to_list(length=amount)


@router.get("/")
@limiter.limit("30/minute")
async def list_levels(
    request: Request,
    tournament_legal: bool | None = None,
    mode: str = "party",
):
    query = {"mode": mode.lower(), "hidden": {"$ne": True}}
    if tournament_legal is not None:
        query["tournament_legal"] = True

    pipeline = [
        {"$match": query},
        *creator_lookup_stages(),
    ]
    return await db.levels.aggregate(pipeline).to_list(length=None)


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #

VALID_MODES_TUP = VALID_MODES  # alias kept for readability below


async def _upload_one(body: LevelCreateRequest):
    """Resolve, validate, and write a single level FROM AN IMGUR LINK.
    Returns (result, None) on success or (None, (status, reason)) on failure.

    This is the existing Discord-bot / admin path: it reads the level code from
    the Imgur description and is gated by an API key at the route. Unchanged."""
    mode = body.mode.lower()
    if mode not in VALID_MODES:
        return None, (400, f"mode must be one of {VALID_MODES}")

    imgur_data = await get_imgur_data(body.imgur_url)
    if not imgur_data:
        return None, (400, "Could not resolve the Imgur link")

    code = imgur_data["code"]
    if not _is_valid_level_code(code):
        return None, (400, "Imgur description is not a valid level code")

    creator_ids = body.creators
    existing = await db.levels.find_one({"code": code})

    if existing:
        if (
            existing.get("hidden")
            and not body.hidden
            and any(cid in existing["creators"] for cid in creator_ids)
        ):
            update = {
                "imgur_url": body.imgur_url,
                "name": imgur_data["title"],
                "creators": creator_ids,
                "mode": mode,
                "hidden": False,
            }
            await db.levels.update_one({"code": code}, {"$set": update})
            return {
                "code": code,
                "created": False,
                "unhidden": True,
                "tournament_legal": existing.get("tournament_legal", False),
                **update,
            }, None

        return None, (409, "A level with that code already exists")

    level_doc = {
        "imgur_url": body.imgur_url,
        "name": imgur_data["title"],
        "code": code,
        "mode": mode,
        "creators": creator_ids,
        "tournament_legal": False,
        "hidden": body.hidden,
    }
    await db.levels.insert_one(level_doc)
    return {
        "code": code,
        "name": level_doc["name"],
        "imgur_url": level_doc["imgur_url"],
        "mode": mode,
        "creators": creator_ids,
        "hidden": body.hidden,
        "tournament_legal": False,
        "created": True,
        "unhidden": False,
    }, None


@router.post("/", dependencies=[Depends(require_api_key)])
@limiter.limit("30/minute")
async def create_level(request: Request, body: LevelCreateRequest):
    result, error = await _upload_one(body)
    if error:
        raise HTTPException(error[0], error[1])
    return result


@router.post("/bulk", dependencies=[Depends(require_api_key)])
@limiter.limit("10/minute")
async def bulk_create_levels(
    request: Request, body: List[LevelCreateRequest] = Body(...)
):
    if not body:
        raise HTTPException(400, "Request body must contain at least one level")

    uploaded, failed = [], []
    for item in body:
        result, error = await _upload_one(item)
        if error:
            failed.append({"imgur_url": item.imgur_url, "reason": error[1]})
        else:
            uploaded.append(result)

    return {"uploaded": uploaded, "failed": failed}


@router.post("/from-game")
@limiter.limit("30/minute")
async def create_level_from_game(
    request: Request,
    code: str = Form(..., description="9-char XXXX-YYYY level code"),
    name: str = Form(...),
    mode: str = Form(..., description="party | challenge"),
    gsid: str = Form("", description="optional: when sent it must be the session's gsid"),
    displayName: str = Form("", description="author display name to store/resolve"),
    hidden: bool = Form(False, description="true when the player uploaded 'unlisted'"),
    thumbnail: Optional[UploadFile] = File(None),
    level: Optional[UploadFile] = File(None, description="the level's file (its XML), gzipped"),
    token_gsid: str = Depends(require_session),
):
    """Register a level created in-game by code (no Imgur, no API key).

    The game already has the level code and (optionally) a thumbnail, so unlike
    POST /levels/ this takes them directly. The author is the gsid of the
    session (`Authorization: Bearer <token>` from POST /auth/login); a `gsid`
    field that names someone else is a 401. Without a session anyone could
    claim a level for any player. The level carries the player's display name
    for read-time resolution, and when the game is linked to compuch.gg it is
    credited to the player's Discord account, as the bot's levels are (links.py).

    Idempotent re-register: if the code already exists AND is authored by the
    same gsid, this updates it (name / mode / hidden / thumbnail) instead of
    409ing — so flipping unlisted<->public or fixing the name just works. A code
    owned by a *different* author returns 409.

    Sent as multipart/form-data (an optional thumbnail file may be attached).

    With the level's file along, LVLNet draws its picture at once (fetch.draw_sent); without it, another
    player's Barnyard game fetches the level for that (fetch.queue_picture). A public level waits for the
    bot's forum post (forum_pending, posted by cogs/forum_queue.py once the picture is done or failed). An
    unlisted (hidden) level gets its picture but no post: it is in no list, so its author can give the code
    to a tournament organizer. Turning a level public later posts it then, and hiding it takes the post down.
    """
    code = code.strip().upper()
    if not _is_valid_level_code(code):
        raise HTTPException(400, "code must be a 9-char XXXX-YYYY level code")

    mode_l = mode.strip().lower()
    if mode_l not in VALID_MODES:
        raise HTTPException(400, f"mode must be one of {VALID_MODES}")

    name = name.strip()
    if not name:
        raise HTTPException(400, "name must not be empty")

    gsid = enforce_gsid(token_gsid, gsid)

    display_name = (displayName or "").strip()

    thumbnail_doc = None
    if thumbnail is not None:
        thumbnail_doc = await _process_thumbnail(thumbnail)

    packed = await level.read(SENT_MAX_BYTES + 1) if level is not None else b""
    if len(packed) > SENT_MAX_BYTES:
        packed = b""      # never a reason to refuse the level: a game fetches it then

    # Auto-register the account on first contact; refresh the display name.
    await ensure_account(gsid)
    await update_display_name(gsid, display_name)
    discord = await linked_discord(gsid)
    if discord is not None:
        await name_creator(discord, display_name)

    existing = await db.levels.find_one({"code": code})
    if existing is not None and existing.get("picture_state") == "wrong_author":
        if existing.get("author_gsid") == gsid:
            raise HTTPException(409, "The game says another player made this level")
        await db.levels.delete_one({"_id": existing["_id"]})      # it wasn't theirs: whoever made it takes it over
        existing = None
    if existing is not None:
        if existing.get("author_gsid") != gsid:
            # Owned by someone else (or a discord-authored level). Don't clobber.
            raise HTTPException(409, "A level with that code already exists")

        change = await _relist(existing, hidden)
        change["$set"].update(name=name, mode=mode_l)
        if display_name:
            change["$set"]["author_name"] = display_name
        if thumbnail_doc is not None:
            change["$set"]["thumbnail"] = thumbnail_doc
        if discord is not None and not existing.get("creators"):
            change["$set"]["creators"] = [discord]
        await db.levels.update_one({"code": code}, change)
        if not existing.get("image") and (packed or existing.get("picture_state") != "queued"):
            if not (packed and await draw_sent(code, gsid, packed)):
                await queue_picture(code)
        return {"code": code, "hidden": hidden, "created": False}

    level_doc = {
        "code": code,
        "name": name,
        "mode": mode_l,
        "imgur_url": "",            # game levels have no Imgur source
        "creators": [discord] if discord is not None else [],
        "author_gsid": gsid,        # gsid authorship
        "author_name": display_name or "",
        "tournament_legal": False,  # arbiters set legality later, as today
        "hidden": hidden,
        "thumbnail": thumbnail_doc,
        "source": "game",
        "forum_pending": not hidden,                 # the bot posts it once its picture is drawn
        "forum_pending_since": datetime.now(timezone.utc),
    }
    await db.levels.insert_one(level_doc)
    if not (packed and await draw_sent(code, gsid, packed)):
        await queue_picture(code)
    return {"code": code, "hidden": hidden, "created": True}


# --------------------------------------------------------------------------- #
# A level its author changes in the game: deleted, or taken out of the game's
# lists or put back in them. Barnyard tells LVLNet then.
# --------------------------------------------------------------------------- #

async def _relist(level: dict, hidden: bool) -> dict:
    """What hiding a level, or making it public, changes in it (the update for its document). A hidden level's
    forum posts are taken down; a public one that has none waits for its post."""
    if hidden:
        if not level.get("hidden"):
            await forum.take_down(level, "hidden")
        return {"$set": {"hidden": True, "forum_pending": False}, "$unset": {f: "" for f in forum.POST_FIELDS}}
    change = {"$set": {"hidden": False}}
    if not any(level.get(f) for f in (*forum.POST_FIELDS, "forum_pending")) and level.get("picture_state") != "wrong_author":
        change["$set"].update(forum_pending=True, forum_pending_since=datetime.now(timezone.utc))
    return change


async def _changer(request: Request, trusted: bool = Depends(has_api_key)) -> Optional[str]:
    """Who asks: the gsid of a session, or None for the holder of the API key, who may change any level."""
    return None if trusted else await require_session(request)


async def _level_to_change(code: str, gsid: Optional[str]) -> dict:
    """The level, without its pictures, when this caller may change it: it was uploaded by their game account, or
    their Discord account is one of its creators (what the bot's Remove Level asks for, too). Nobody but an admin
    may once the game said it isn't its uploader's level: it stays hidden."""
    level = await db.levels.find_one({"code": code.strip().upper()}, {"image": 0, "thumbnail": 0})
    if level is None:
        raise HTTPException(404, "Level not found")
    if gsid is None:
        return level
    discord = await linked_discord(gsid)
    theirs = level.get("author_gsid") == gsid or (discord is not None and discord in (level.get("creators") or []))
    if not theirs or level.get("picture_state") == "wrong_author":
        raise HTTPException(403, "Only the level's author can change it")
    return level


@router.delete("/{code}")
@limiter.limit("30/minute")
async def delete_level(request: Request, code: str, gsid: Optional[str] = Depends(_changer)):
    """The level's author deleted it in the game (session), or an admin takes it out (API key): it goes, and the bot
    removes its forum posts. 404 when LVLNet doesn't have it, 403 when it isn't the caller's."""
    level = await _level_to_change(code, gsid)
    await forum.take_down(level, "deleted")
    await db.levels.delete_one({"_id": level["_id"]})
    # One a game is fetching right now stays: its answer finds no level and does nothing.
    await db.level_fetch_jobs.delete_many({"code": level["code"], "kind": {"$in": ["picture", "check"]}, "state": "queued"})
    return {"code": level["code"], "removed": True}


@router.patch("/{code}/listing")
@limiter.limit("30/minute")
async def set_level_listing(request: Request, code: str, body: ListingRequest, gsid: Optional[str] = Depends(_changer)):
    """The level's author took it out of the game's lists (hidden true) or published it (false): the same here. A
    hidden level stays reachable by its code, and is in no list, no random draw and not on the forum."""
    mode = (body.mode or "").strip().lower()
    if mode and mode not in VALID_MODES:
        raise HTTPException(400, f"mode must be one of {VALID_MODES}")
    level = await _level_to_change(code, gsid)
    change = await _relist(level, body.hidden) if bool(level.get("hidden")) != body.hidden else {}
    # Published as another kind of level than it was uploaded as. A tournament legal one stays what the arbiters saw.
    if mode and not body.hidden and mode != level.get("mode") and not level.get("tournament_legal"):
        change.setdefault("$set", {})["mode"] = mode
    if change:
        await db.levels.update_one({"_id": level["_id"]}, change)
    return {"code": level["code"], "hidden": body.hidden, "changed": bool(change)}


HIDDEN_NAME_MAX = 100     # compuch.gg drops a longer name (adapters/lvlnet.py NAME_MAX)
HIDDEN_AUTHOR_MAX = 40    # and a longer creator name (CREATOR_NAME_MAX)


@router.post("/hidden", dependencies=[Depends(require_api_key)])
@limiter.limit("30/minute")
async def create_hidden_level(request: Request, body: HiddenLevelRequest):
    """An organizer's hidden upload of a tournament stage, from compuch.gg's stagelist page.

    It works as a bot upload does (POST /levels/): the Imgur link's title is the
    level's name and its description the code. The one addition is the author:
    `author_name` is the author shown, since the uploader (an organizer) is not
    the author; with `creator_id` the level is credited to that Discord user as
    a bot upload is (and a users record is seeded with the name if LVLNet has
    none yet).

    The level is stored hidden, so it stays out of every list (GET /levels/,
    /levels/random, the public /levels/batch) and the forum, while compuch.gg,
    which holds the API key, reads it through /levels/batch for the event's
    secret stagelist.

    Uploading the same level again updates its Imgur link, name and author while
    it is still hidden. A level that is already public is refused (409, detail
    {reason: "public", code, message}): it is no secret. So is a level a player
    uploaded from the game (reason "from_game"): it is theirs. An Imgur link that
    does not resolve, or whose description is not a level code, is a 400
    {reason: "imgur", message}; other bad input is a 400 with a text detail.
    """
    mode_l = body.mode.strip().lower()
    if mode_l not in VALID_MODES:
        raise HTTPException(400, f"mode must be one of {VALID_MODES}")
    author_name = body.author_name.strip()
    if not author_name or len(author_name) > HIDDEN_AUTHOR_MAX:
        raise HTTPException(400, f"author_name must be 1 to {HIDDEN_AUTHOR_MAX} characters")
    discord_id = None
    if body.creator_id is not None and body.creator_id.strip():
        creator_id = body.creator_id.strip()
        if not creator_id.isdigit() or not 17 <= len(creator_id) <= 20:
            raise HTTPException(400, "creator_id must be a Discord ID")
        discord_id = int(creator_id)

    imgur_url = body.imgur_url.strip()
    imgur_data = await get_imgur_data(imgur_url)
    if not imgur_data:
        raise HTTPException(400, {
            "reason": "imgur",
            "message": "Could not resolve the Imgur link",
        })
    code = imgur_data["code"].strip().upper()
    if not _is_valid_level_code(code):
        raise HTTPException(400, {
            "reason": "imgur",
            "message": "The Imgur post's description is not a level code",
        })
    name = (imgur_data["title"] or "Untitled").strip()[:HIDDEN_NAME_MAX] or "Untitled"

    existing = await db.levels.find_one(
        {"code": code}, {"_id": 0, "hidden": 1, "author_gsid": 1}
    )
    if existing is not None and not existing.get("hidden"):
        raise HTTPException(409, {
            "reason": "public",
            "code": code,
            "message": "This level is already public on LVLNet, so it is not secret",
        })
    if existing is not None and existing.get("author_gsid"):
        raise HTTPException(409, {
            "reason": "from_game",
            "code": code,
            "message": "A player uploaded this level from the game; add it by its code",
        })

    if discord_id is not None:
        # The bot keeps Discord's current display name here; never overwrite it.
        await db.users.update_one(
            {"discord_id": discord_id},
            {"$setOnInsert": {"discord_id": discord_id, "username": author_name}},
            upsert=True,
        )

    fields = {
        "imgur_url": imgur_url,
        "name": name,
        "mode": mode_l,
        "creators": [discord_id] if discord_id is not None else [],
        "hidden": True,
    }

    if existing is not None:
        update = {"$set": fields}
        if discord_id is None:
            update["$set"]["author_name"] = author_name
        else:
            update["$unset"] = {"author_name": ""}
        await db.levels.update_one({"code": code}, update)
        return {"code": code, "name": name, "hidden": True, "created": False}

    level_doc = {
        "code": code,
        "tournament_legal": False,  # arbiters decide, as for every upload
        "uploaded_by": "compuch.gg",
        **fields,
    }
    if discord_id is None:
        level_doc["author_name"] = author_name
    await db.levels.insert_one(level_doc)
    return {"code": code, "name": name, "hidden": True, "created": True}
