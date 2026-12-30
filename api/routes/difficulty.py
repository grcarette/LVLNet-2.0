"""Challenge tries in, map difficulty out (CompUCH CHALLENGE_PLAN.md 1b; the model is in api/difficulty.py).

  POST /tries                      (session) a CompUCH client's level visits, at most 20 a call
  POST /difficulty                 (session optional) tiers for levels, and "about N tries for you"
                                   with a session
  GET  /difficulty/for-my-skill    (session) levels you'd clear in about 3 to 15 tries, easiest first
  POST /difficulty/fit             (API key) runs the nightly fit now

A player's skill (theta) is never returned: only the tries it predicts.
"""
import math
import re
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from pymongo import UpdateOne

from api.utils import limiter, require_api_key
from .. import difficulty as model
from ..auth import require_session
from ..db import db

router = APIRouter(tags=["difficulty"])

CODE = re.compile(r"^[A-Z0-9]{4}-[A-Z0-9]{4}$")
KEPT_CLEARS = 500        # only the first one is used; a long speedrunning session can have thousands
VISIT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _code(raw: str) -> str:
    code = (raw or "").strip().upper()
    if len(code) == 8 and "-" not in code:
        code = code[:4] + "-" + code[4:]
    if not CODE.match(code):
        raise HTTPException(400, f"not a level code: {raw!r}")
    return code


class Visit(BaseModel):
    id: str = Field(..., description="the client's id for this visit; sending it again changes nothing")
    code: str
    players: int = Field(1, ge=1, le=4)
    before: int = Field(0, ge=0, le=1_000_000, description="the player's tries on this level before this visit")
    tries: int = Field(..., ge=1, le=100_000)
    clears: List[int] = Field(default_factory=list, max_length=100_000, description="which tries of this visit cleared, 1-based")
    best: Optional[float] = Field(None, ge=0, le=36000, description="best clear time this visit, seconds")
    attempts: Optional[int] = Field(None, ge=0, description="the game's own Attempts count for the level")
    successes: Optional[int] = Field(None, ge=0, description="the game's own Successes count")
    finish: Optional[float] = Field(None, ge=0, le=1, description="the game's share of players who finish the level")
    tried: Optional[int] = Field(None, ge=0, description="the game's own count of players who tried it")
    plays: Optional[int] = Field(None, ge=0, description="the game's own Played count")
    at: Optional[int] = Field(None, description="when the visit ended, unix seconds (the client's clock)")


class TriesBatch(BaseModel):
    visits: List[Visit] = Field(..., min_length=1, max_length=20)


@router.post("/tries")
@limiter.limit("30/minute")
async def post_tries(request: Request, body: TriesBatch, gsid: str = Depends(require_session)):
    """Store a batch of level visits for the session's player. A visit id already stored is left as it
    was, so a client may resend a batch it got no answer for."""
    now = datetime.now(timezone.utc)
    ops = []
    for v in body.visits:
        if not VISIT_ID.match(v.id):
            raise HTTPException(400, "visit id must be 8 to 64 letters, digits, '-' or '_'")
        clears = sorted(set(v.clears))
        if any(c < 1 or c > v.tries for c in clears):
            raise HTTPException(400, "clears must be tries of this visit (1 to tries)")
        if v.successes is not None and v.attempts is not None and v.successes > v.attempts:
            raise HTTPException(400, "successes can't exceed attempts")
        doc = {
            "gsid": gsid, "visit_id": v.id, "code": _code(v.code), "players": v.players,
            "before": v.before, "tries": v.tries, "clears": clears[:KEPT_CLEARS], "best": v.best,
            "attempts": v.attempts, "successes": v.successes, "finish": v.finish, "tried": v.tried, "plays": v.plays, "at": v.at, "received_at": now,
        }
        ops.append(UpdateOne({"gsid": gsid, "visit_id": v.id}, {"$setOnInsert": doc}, upsert=True))
    result = await db.tries.bulk_write(ops, ordered=False)
    return {"stored": result.upserted_count, "known": len(ops) - result.upserted_count}


async def optional_session(request: Request) -> Optional[str]:
    """The session's gsid when a valid one is sent, else None (never a 401)."""
    if not request.headers.get("Authorization"):
        return None
    try:
        return await require_session(request)
    except HTTPException:
        return None


async def _theta(gsid: Optional[str]) -> float:
    if not gsid:
        return 0.0
    skill = await db.player_skill.find_one({"gsid": gsid}, {"theta": 1, "established": 1})
    return float(skill["theta"]) if skill and skill.get("established") else 0.0


class LevelCounts(BaseModel):
    code: str
    attempts: Optional[int] = Field(None, ge=0)
    successes: Optional[int] = Field(None, ge=0)
    finish: Optional[float] = Field(None, ge=0, le=1)
    tried: Optional[int] = Field(None, ge=0)
    plays: Optional[int] = Field(None, ge=0)


class DifficultyQuery(BaseModel):
    players: int = Field(1, ge=1, le=4)
    levels: List[LevelCounts] = Field(..., min_length=1, max_length=60)


@router.post("/difficulty")
@limiter.limit("120/minute")
async def post_difficulty(request: Request, body: DifficultyQuery, gsid: Optional[str] = Depends(optional_session)):
    """Per level: {tier: easy|medium|hard, extreme?: true, rated: bool, triesForYou?: int}. An extreme level says
    "hard" as well, because Barnyard before 1.0.8 knows only three tiers. A level LVLNet has no tries
    for gets a rough tier from the game's own counts sent with it (rated false); with neither, it is
    left out. triesForYou comes only with a session."""
    if body.players != 1:
        return {"levels": {}}   # 1-player boards only, for now
    codes = {}
    for item in body.levels:
        codes[_code(item.code)] = item
    stored = {d["code"]: d async for d in db.level_difficulty.find({"code": {"$in": list(codes)}, "players": 1})}
    lam = await model.current_lambda()
    theta = await _theta(gsid)
    out = {}
    for code, item in codes.items():
        d = stored.get(code)
        if d is not None:
            b, rated = float(d["b"]), bool(d.get("rated"))
        else:
            b, rated = model.start_b((item.attempts, item.successes, item.finish, item.tried, item.plays), lam), False
            if b is None:
                continue
        how = model.tier(model.expected_tries(0.0, b, lam))
        entry = {"tier": "hard" if how == "extreme" else how, "rated": rated}
        if how == "extreme":
            entry["extreme"] = True
        if gsid:
            entry["triesForYou"] = max(1, int(round(model.expected_tries(theta, b, lam))))
        out[code] = entry
    return {"levels": out}


@router.get("/difficulty/for-my-skill")
@limiter.limit("30/minute")
async def for_my_skill(request: Request, players: int = Query(1, ge=1, le=4), limit: int = Query(60, ge=1, le=100),
                       gsid: str = Depends(require_session)):
    """Rated levels you'd clear in about 3 to 15 tries, easiest first, without the ones you have cleared
    (as far as LVLNet knows) or that LVLNet keeps hidden. [{code, triesForYou}]."""
    if players != 1:
        return {"levels": []}
    lam = await model.current_lambda()
    theta = await _theta(gsid)
    lo = theta + model.gap_for(model.SKILL_WINDOW[0], lam)
    hi = theta + model.gap_for(model.SKILL_WINDOW[1], lam)
    cleared = set(await db.tries.distinct("code", {"gsid": gsid, "clears.0": {"$exists": True}}))
    hidden = set(await db.levels.distinct("code", {"hidden": True}))
    out = []
    cursor = db.level_difficulty.find({"players": 1, "rated": True, "b": {"$gte": lo, "$lte": hi}}, {"code": 1, "b": 1}).sort("b", 1)
    async for d in cursor:
        if d["code"] in cleared or d["code"] in hidden:
            continue
        out.append({"code": d["code"], "triesForYou": max(1, int(round(model.expected_tries(theta, float(d["b"]), lam))))})
        if len(out) >= limit:
            break
    return {"levels": out}


@router.post("/difficulty/fit", dependencies=[Depends(require_api_key)])
async def fit_now(request: Request):
    """Runs the fit now (it also runs every night)."""
    summary = await model.run_fit()
    summary["fitted_at"] = summary["fitted_at"].isoformat()
    return summary
