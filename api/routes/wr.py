"""World-record notifications (CompUCH CHALLENGE_PLAN.md 2): records set by CompUCH players, opt-in per level.

  POST /wr                        (session) "my run is the level's new world record" (the game's own reply said so)
  PUT  /wr/track                  (session) this player's choice for a level: off, mine (my WR beaten) or every
  GET  /wr/track?code=&players=   (session) that choice
  GET  /wr/notifications          (session) new records on the levels this player tracks, newest first, and
                                  the player's choices (so the client asks once, when the computer opens)

Who gets one: "every" lists every record on the level set after the choice was made; "mine" only those that
took the record from this player, so after someone beats it, only the first notifies, and it re-arms once
they hold the record again. Nobody is notified of their own record. Each notification names the record's
ghost (api/routes/ghosts.py) when its setter uploaded one, else none ("NO GHOST" in the client).

A modified client could report a record it never set: the client reads the game's real board before it
lists one, and the ghost's length has to match the time when it is uploaded.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from api.utils import limiter
from ..auth import require_session
from ..db import db

router = APIRouter(tags=["wr"])

CODE = re.compile(r"^[A-Z0-9]{4}-[A-Z0-9]{4}$")
BOARDS = ("fastest", "coins")
MODES = ("off", "mine", "every")
KEEP_DAYS = 90
MAX_LIST = 100


def _code(raw: str) -> str:
    code = (raw or "").strip().upper()
    if len(code) == 8 and "-" not in code:
        code = code[:4] + "-" + code[4:]
    if not CODE.match(code):
        raise HTTPException(400, f"not a level code: {raw!r}")
    return code


def _unix(at) -> int:
    if not at:
        return 0
    return int(at.replace(tzinfo=at.tzinfo or timezone.utc).timestamp())


class Holder(BaseModel):
    gsid: str = Field(..., min_length=1, max_length=64)
    name: str = Field("", max_length=64)
    seconds: float = Field(..., gt=0, le=36000)


class Record(BaseModel):
    code: str
    players: int = Field(1, ge=1, le=1, description="1P boards only, for now")
    board: str = Field(..., description="'fastest' or 'coins'")
    seconds: float = Field(..., gt=0, le=36000)
    name: str = Field("", max_length=64, description="the setter's name as the game shows it")
    level_name: str = Field("", max_length=100)
    second: Optional[Holder] = Field(None, description="the board's second place in the game's reply")
    prev_own: Optional[float] = Field(None, gt=0, le=36000, description="the setter's own best before this run, if known")


@router.post("/wr")
@limiter.limit("20/minute")
async def post_record(request: Request, body: Record, gsid: str = Depends(require_session)):
    """Store a new world record. Sending the same one again stores nothing new. The previous holder is the
    fastest of: the board's second place, the setter's own last best, and the fastest record stored."""
    code = _code(body.code)
    if body.board not in BOARDS:
        raise HTTPException(400, "board must be 'fastest' or 'coins'")
    if body.second is not None and body.second.seconds < body.seconds:
        raise HTTPException(422, "the second place can't be faster than the record")
    candidates = []
    if body.second is not None and body.second.gsid != gsid:
        candidates.append((body.second.seconds, body.second.gsid, body.second.name))
    if body.prev_own is not None and body.prev_own > body.seconds:
        candidates.append((body.prev_own, gsid, body.name))
    known = await db.wr_events.find_one({"code": code, "players": body.players, "board": body.board,
                                         "seconds": {"$gt": body.seconds}}, sort=[("seconds", 1)])
    if known:
        candidates.append((known["seconds"], known["gsid"], known.get("name", "")))
    prev = min(candidates, key=lambda c: c[0]) if candidates else None
    now = datetime.now(timezone.utc)
    doc = {
        "code": code, "players": body.players, "board": body.board, "gsid": gsid, "seconds": round(body.seconds, 3),
        "name": body.name, "level_name": body.level_name, "at": now,
        "prev_gsid": prev[1] if prev else None, "prev_name": prev[2] if prev else None,
        "prev_seconds": round(prev[0], 3) if prev else None,
    }
    key = {k: doc[k] for k in ("code", "players", "board", "gsid", "seconds")}
    try:
        result = await db.wr_events.update_one(key, {"$setOnInsert": doc}, upsert=True)
    except DuplicateKeyError:
        return {"stored": False}
    return {"stored": result.upserted_id is not None}


class Track(BaseModel):
    code: str
    players: int = Field(1, ge=1, le=1)
    mode: str


@router.put("/wr/track")
@limiter.limit("60/minute")
async def put_track(request: Request, body: Track, gsid: str = Depends(require_session)):
    code = _code(body.code)
    if body.mode not in MODES:
        raise HTTPException(400, "mode must be 'off', 'mine' or 'every'")
    key = {"gsid": gsid, "code": code, "players": body.players}
    if body.mode == "off":
        await db.wr_track.delete_one(key)
    else:
        await db.wr_track.update_one(key, {"$set": {"mode": body.mode}, "$setOnInsert": {"since": datetime.now(timezone.utc)}}, upsert=True)
    return {"code": code, "players": body.players, "mode": body.mode}


@router.get("/wr/track")
@limiter.limit("120/minute")
async def get_track(request: Request, code: str = Query(...), players: int = Query(1, ge=1, le=4), gsid: str = Depends(require_session)):
    code = _code(code)
    t = await db.wr_track.find_one({"gsid": gsid, "code": code, "players": players})
    return {"code": code, "players": players, "mode": t["mode"] if t else "off"}


async def _ghost(e) -> Optional[str]:
    near = {"$gte": e["seconds"] - 0.0005, "$lte": e["seconds"] + 0.0005}
    key = {"code": e["code"], "players": e["players"], "board": e["board"], "gsid": e["gsid"], "seconds": near}
    g = await db.ghosts.find_one(key, {"hash": 1})
    if not g:
        g = await db.ghost_wrs.find_one(key, {"hash": 1}, sort=[("at", -1)])
    return g["hash"] if g else None


@router.get("/wr/notifications")
@limiter.limit("60/minute")
async def notifications(request: Request, gsid: str = Depends(require_session)):
    """The new records on this player's tracked levels, newest first (the last 90 days, at most 100), and
    every level the player tracks."""
    now = datetime.now(timezone.utc)
    tracks = {}
    async for t in db.wr_track.find({"gsid": gsid}):
        tracks[(t["code"], t["players"])] = t
    out = []
    if tracks:
        oldest = now - timedelta(days=KEEP_DAYS)
        codes = sorted({c for c, _ in tracks})
        cursor = db.wr_events.find({"code": {"$in": codes}, "gsid": {"$ne": gsid}, "at": {"$gte": oldest}}).sort("at", -1).limit(1000)
        async for e in cursor:
            t = tracks.get((e["code"], e["players"]))
            if not t:
                continue
            since = t.get("since")
            if since and e["at"].replace(tzinfo=e["at"].tzinfo or timezone.utc) < since.replace(tzinfo=since.tzinfo or timezone.utc):
                continue
            yours = e.get("prev_gsid") == gsid
            if t["mode"] == "mine" and not yours:
                continue
            out.append({
                "id": str(e["_id"]), "code": e["code"], "players": e["players"], "board": e["board"],
                "gsid": e["gsid"], "name": e.get("name", ""), "seconds": e["seconds"], "level_name": e.get("level_name", ""),
                "prev_gsid": e.get("prev_gsid"), "prev_name": e.get("prev_name"), "prev_seconds": e.get("prev_seconds"),
                "yours": yours, "at": _unix(e["at"]), "ghost": await _ghost(e),
            })
            if len(out) >= MAX_LIST:
                break
    listed = [{"code": c, "players": p, "mode": t["mode"]} for (c, p), t in sorted(tracks.items())]
    return {"now": _unix(now), "tracked": len(tracks), "tracks": listed, "notifications": out}
