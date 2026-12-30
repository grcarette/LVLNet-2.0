"""Ghosts of challenge runs (CompUCH CHALLENGE_PLAN.md 4): watch-only recordings of one character.

  POST /ghosts                   (session) a CompUCH client's personal-best ghost for one board
  GET  /ghosts?code=&players=    the ghosts kept for a level: whose, which board, the time, the file's hash
  GET  /ghosts/blob/{sha256}     the file itself (its name is its hash, so it never changes: cached forever)

Kept: each player's best on each board (code, players, board), where a slower upload changes nothing and a
faster one replaces it, plus every ghost the client said was a world record when it was set (the WR history,
ghost_wrs). A replaced file is deleted unless the history or another board still uses it.

The file (.uchghost, CompUCH Features/Ghosts/GhostFile.cs) is checked before it is kept: its header must
name the same level, players, board and time as the upload and the session's player, its body must inflate,
and its samples up to the flag must last about as long as the time (a ghost is evidence for a record, not
proof). After the flag the recorder keeps the victory dance until the scoreboard: the header's "after" says
how long, at most MAX_AFTER seconds.

Files live in Mongo (ghost_blobs, _id = sha256); object storage such as R2 can take over behind _store,
_load and _drop without the client noticing.
"""
import base64
import binascii
import hashlib
import re
import struct
import zlib
from datetime import datetime, timezone

from bson.binary import Binary
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from api.utils import limiter
from ..auth import require_session
from ..db import db
from .wr import level_changed

router = APIRouter(tags=["ghosts"])

CODE = re.compile(r"^[A-Z0-9]{4}-[A-Z0-9]{4}$")
HASH = re.compile(r"^[0-9a-f]{64}$")
BOARDS = ("fastest", "coins")
MAGIC = b"UCHGHO01"
MAX_FILE = 512 * 1024
MAX_BODY = 8 * 1024 * 1024
MAX_LIST = 1000
# The recorder samples about 30 times a second and adds the run's final pose at the game's time.
DURATION_SLACK = 0.5
MAX_AFTER = 5.0   # the dance after the flag (the game's DanceTime, then the scoreboard)


def _code(raw: str) -> str:
    code = (raw or "").strip().upper()
    if len(code) == 8 and "-" not in code:
        code = code[:4] + "-" + code[4:]
    if not CODE.match(code):
        raise HTTPException(400, f"not a level code: {raw!r}")
    return code


class GhostUpload(BaseModel):
    code: str
    players: int = Field(1, ge=1, le=1, description="1P boards only, for now")
    board: str = Field(..., description="'fastest' or 'coins'")
    seconds: float = Field(..., gt=0, le=3600)
    wr: bool = Field(False, description="the game said this time set a world record")
    data: str = Field(..., max_length=(MAX_FILE * 4) // 3 + 8, description="the .uchghost file, base64")


def _uvar(b: bytes, p: int):
    v = shift = 0
    while True:
        if p >= len(b):
            raise ValueError("cut short")
        x = b[p]
        p += 1
        v |= (x & 0x7F) << shift
        if not x & 0x80:
            return v, p
        shift += 7
        if shift > 35:
            raise ValueError("bad varint")


def _svar(b: bytes, p: int):
    u, p = _uvar(b, p)
    return (u >> 1) ^ -(u & 1), p


def parse(data: bytes):
    """The header (dict) and the run's length in seconds from the samples. Raises ValueError."""
    if len(data) < 20 or data[:8] != MAGIC:
        raise ValueError("not a ghost file")
    (hl,) = struct.unpack_from("<i", data, 8)
    if hl < 0 or 12 + hl + 8 > len(data):
        raise ValueError("bad header length")
    header = {}
    for line in data[12:12 + hl].decode("utf-8").split("\n"):
        if "\t" in line:
            k, v = line.split("\t", 1)
            header[k] = v
    p = 12 + hl
    raw_len, packed_len = struct.unpack_from("<ii", data, p)
    p += 8
    if raw_len < 0 or raw_len > MAX_BODY or packed_len < 0 or p + packed_len != len(data):
        raise ValueError("bad sizes")
    d = zlib.decompressobj(-15)
    body = d.decompress(data[p:p + packed_len], MAX_BODY + 1)
    if len(body) != raw_len:
        raise ValueError("body doesn't inflate to its size")
    # Walk the records: strings, nodes and samples (GhostFile.cs), summing the samples' clock steps.
    q, ms, samples, nodes = 0, 0, 0, 0
    while q < len(body):
        op = body[q]
        q += 1
        if op == 1:
            _, q = _uvar(body, q)
            n, q = _uvar(body, q)
            q += n
        elif op == 2:
            n, q = _uvar(body, q)
            nodes = max(nodes, n + 1)
        elif op == 3:
            dt, q = _uvar(body, q)
            ms += dt
            samples += 1
            _, q = _svar(body, q)
            _, q = _svar(body, q)
            while True:
                k, q = _uvar(body, q)
                if k == 0:
                    break
                if k > nodes:
                    raise ValueError("a node used before it was defined")
                m, q = _uvar(body, q)
                if m & 1:
                    q += 1
                if m & 2:
                    for _ in range(3):
                        _, q = _svar(body, q)
                if m & 4:
                    _, q = _svar(body, q)
                if m & 8:
                    for _ in range(2):
                        _, q = _svar(body, q)
                if m & 16:
                    _, q = _uvar(body, q)
                if m & 32:
                    q += 4
                if m & 64:
                    q += 1
                if m & 128:
                    for _ in range(2):
                        _, q = _svar(body, q)
                if m & 256:
                    _, q = _uvar(body, q)
                if m & 512:
                    has = body[q]
                    q += 1
                    if has:
                        q += 20
        else:
            raise ValueError(f"bad record {op}")
        if q > len(body):
            raise ValueError("cut short")
    if samples < 2:
        raise ValueError("too few samples")
    return header, ms / 1000.0, samples


async def _store(h: str, data: bytes):
    await db.ghost_blobs.update_one(
        {"_id": h},
        {"$setOnInsert": {"_id": h, "data": Binary(data), "size": len(data), "at": datetime.now(timezone.utc)}},
        upsert=True,
    )


async def _load(h: str):
    doc = await db.ghost_blobs.find_one({"_id": h})
    return bytes(doc["data"]) if doc else None


async def _drop(h: str):
    if await db.ghosts.find_one({"hash": h}, {"_id": 1}) or await db.ghost_wrs.find_one({"hash": h}, {"_id": 1}):
        return
    await db.ghost_blobs.delete_one({"_id": h})


@router.post("/ghosts")
@limiter.limit("30/minute")
async def post_ghost(request: Request, body: GhostUpload, gsid: str = Depends(require_session)):
    """Keep a player's ghost for one board if it beats the one kept. A slower or equal time is answered
    200 with stored false, so a client never retries it."""
    code = _code(body.code)
    if body.board not in BOARDS:
        raise HTTPException(400, "board must be 'fastest' or 'coins'")
    try:
        data = base64.b64decode(body.data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "data isn't base64")
    if len(data) > MAX_FILE:
        raise HTTPException(413, "ghost file too big")
    try:
        header, duration, samples = parse(data)
    except (ValueError, UnicodeDecodeError, struct.error, zlib.error) as e:
        raise HTTPException(422, f"not a ghost file: {e}")
    try:
        h_code = _code(header.get("code", ""))
        h_players = int(float(header.get("players", "0")))
        h_seconds = float(header.get("seconds", "nan"))
        h_coins = header.get("allCoins", "0") in ("1", "1.0", "true")
        h_after = float(header.get("after", "0") or 0)
    except (ValueError, HTTPException):
        raise HTTPException(422, "the ghost's header is incomplete")
    if h_code != code or h_players != body.players or not abs(h_seconds - body.seconds) < 0.002:
        raise HTTPException(422, "the ghost is of another run than the upload names")
    if body.board == "coins" and not h_coins:
        raise HTTPException(422, "an all-coins ghost must have every coin")
    if header.get("gsid") and header["gsid"] != gsid:
        raise HTTPException(422, "the ghost was recorded by another player")
    if not 0 <= h_after <= MAX_AFTER:
        raise HTTPException(422, "the ghost's dance after the flag is too long")
    if abs(duration - h_after - body.seconds) > DURATION_SLACK:
        raise HTTPException(422, f"the ghost's run lasts {duration - h_after:.2f} s, not {body.seconds:.2f} s")

    h = hashlib.sha256(data).hexdigest()
    key = {"code": code, "players": body.players, "board": body.board, "gsid": gsid}
    old = await db.ghosts.find_one(key)
    if old and old["seconds"] <= body.seconds + 0.0005:
        return {"stored": False, "hash": old["hash"], "reason": "a faster or equal ghost is kept"}
    now = datetime.now(timezone.utc)
    await _store(h, data)
    doc = dict(key, seconds=round(body.seconds, 3), hash=h, size=len(data), samples=samples, at=now, wr=body.wr,
               name=(header.get("name") or "")[:64])
    await db.ghosts.replace_one(key, doc, upsert=True)
    if body.wr:
        await db.ghost_wrs.insert_one(dict(doc))
    level_changed(code)
    if old and old["hash"] != h:
        await _drop(old["hash"])
    return {"stored": True, "hash": h}


@router.get("/ghosts")
@limiter.limit("120/minute")
async def list_ghosts(request: Request, code: str = Query(...), players: int = Query(1, ge=1, le=4)):
    """The ghosts kept for a level, fastest first: enough to mark the leaderboard's runs that have one."""
    code = _code(code)
    cursor = db.ghosts.find({"code": code, "players": players},
                            {"_id": 0, "gsid": 1, "board": 1, "seconds": 1, "hash": 1, "size": 1, "at": 1, "wr": 1}
                            ).sort("seconds", 1).limit(MAX_LIST)
    out = []
    async for g in cursor:
        at = g.get("at")
        out.append({
            "gsid": g["gsid"], "board": g["board"], "seconds": g["seconds"], "hash": g["hash"],
            "size": g.get("size", 0), "wr": bool(g.get("wr")),
            "at": int(at.replace(tzinfo=at.tzinfo or timezone.utc).timestamp()) if at else 0,
        })
    return {"code": code, "players": players, "ghosts": out}


@router.get("/ghosts/blob/{h}")
@limiter.limit("120/minute")
async def get_blob(request: Request, h: str):
    if not HASH.match(h):
        raise HTTPException(400, "not a sha256")
    data = await _load(h)
    if data is None:
        raise HTTPException(404, "no such ghost")
    return Response(content=data, media_type="application/octet-stream",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})
