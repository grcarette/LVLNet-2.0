"""The level-picture art kit, kept in LVLNet's own database (api/level_render.py).

The kit is game art: it never goes in the repository and no route hands it out. Its owner uploads a zip of it
once (PUT /render-kit with the API key; tools/upload_render_kit.py does it). LVLNet checks the zip, unpacks it,
starts drawing with it at once, and keeps it in the GridFS bucket "render_kit", replacing the one before. Each
start (main.py's lifespan) unpacks the stored kit again, since the server's disk doesn't last between deploys.
GET /render-kit/status (API key) says whether a kit is in use and where it came from; never its files.
"""
import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from .. import level_render
from ..db import db
from ..utils import limiter, require_api_key

router = APIRouter(tags=["render-kit"])

BUCKET = "render_kit"
FILENAME = "kit.zip"


def _bucket():
    return AsyncIOMotorGridFSBucket(db, bucket_name=BUCKET)


async def load_stored_kit() -> bool:
    """At startup: unpack the stored kit, if there is one, and draw with it. False when there is none."""
    if level_render.kit_source() == "folder":
        return False
    try:
        stream = await _bucket().open_download_stream_by_name(FILENAME)
    except Exception:  # gridfs.NoFile: nothing uploaded yet
        return False
    data = await stream.read()
    folder = await asyncio.to_thread(level_render.unpack_kit, data)
    level_render.use_stored_kit(folder)
    return True


@router.put("/render-kit", dependencies=[Depends(require_api_key)])
@limiter.limit("5/hour")
async def upload_render_kit(request: Request):
    """The body is the kit's zip. 413 past the size cap, 400 for a zip that isn't a kit; otherwise it is in use
    from now on and stored for the next start."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > level_render.MAX_KIT_ZIP_BYTES:
        raise HTTPException(413, "the kit's zip is too big")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > level_render.MAX_KIT_ZIP_BYTES:
            raise HTTPException(413, "the kit's zip is too big")
        chunks.append(chunk)
    data = b"".join(chunks)
    try:
        folder = await asyncio.to_thread(level_render.unpack_kit, data)
    except level_render.RenderRefused as e:
        raise HTTPException(400, str(e))

    bucket = _bucket()
    new_id = await bucket.upload_from_stream(
        FILENAME, data, metadata={"uploaded_at": datetime.now(timezone.utc), "bytes": len(data)})
    async for old in db[BUCKET + ".files"].find({"filename": FILENAME, "_id": {"$ne": new_id}}, {"_id": 1}):
        await bucket.delete(old["_id"])
    level_render.use_stored_kit(folder)
    return {"stored": True, "bytes": len(data), "in_use": level_render.kit_source()}


@router.get("/render-kit/status", dependencies=[Depends(require_api_key)])
@limiter.limit("30/minute")
async def render_kit_status(request: Request):
    stored = await db[BUCKET + ".files"].find_one({"filename": FILENAME}, {"length": 1, "metadata": 1}, sort=[("uploadDate", -1)])
    return {
        "in_use": level_render.kit_source(),
        "stored": stored is not None,
        "stored_bytes": stored["length"] if stored else None,
        "uploaded_at": (stored.get("metadata") or {}).get("uploaded_at") if stored else None,
    }
