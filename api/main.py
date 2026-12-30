import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api.routes.auth import router as auth_router
from api.routes.difficulty import router as difficulty_router
from api.routes.drafts import router as drafts_router
from api.routes.fetch import router as fetch_router
from api.routes.render_kit import load_stored_kit, router as render_kit_router
from api.routes.ghosts import router as ghosts_router
from api.routes.wr import router as wr_router
from api.routes.packs import router as packs_router
from api.routes.levels import router as levels_router
from api.routes.times import router as times_router
from api.routes.versions import router as versions_router
from api.utils import limiter
from api import copies, pictures
from api.catalog import levels, warm
from api.db import db
from api.difficulty import nightly as difficulty_nightly
from api.level_store import REMOVALS, REMOVALS_KEPT_DAYS
from api.links import credit_all
from api.storage import is_full, router as storage_router, shrink_at_start


async def tidy_pictures():
    """The stored thumbnails small, then every picture out of the levels (storage.py, pictures.py): both happen once.
    Then, for as long as this runs, copies of the pictures that levels only link to (copies.py)."""
    await shrink_at_start()
    try:
        if await pictures.move_all(db):
            levels.look_fully()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[pictures] moving them stopped; the next start goes on: {type(e).__name__}: {e}")
    await copies.keep_copying()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Indexes for the leaderboard read/write paths. create_index is idempotent,
    # and we never block startup if Mongo is briefly unavailable.
    try:
        await db.times.create_index(
            [("pack_id", 1), ("version", 1), ("mode", 1), ("total_seconds", 1)],
            name="board_rank",
        )
        await db.times.create_index(
            [
                ("pack_id", 1),
                ("version", 1),
                ("mode", 1),
                ("gsid", 1),
                ("total_seconds", 1),
                ("created_at", 1),
            ],
            name="player_best",
        )
        await db.times.create_index(
            [("pack_id", 1), ("version", 1), ("mode", 1), ("deaths", 1), ("total_seconds", 1)],
            name="deathless_board",
        )

        # --- Ratings / accounts (pack voting) ---
        await db.ratings.create_index(
            [("pack_id", 1), ("gsid", 1)], name="rating_unique", unique=True
        )
        await db.accounts.create_index([("gsid", 1)], name="account_gsid", unique=True)

        # --- Auth sessions & Steam bindings ---
        # Token lookup on every authenticated request.
        await db.sessions.create_index([("token", 1)], name="session_token", unique=True)
        # TTL cleanup: Mongo reaps the row when expires_at passes. require_session
        # also checks expiry explicitly, so the lazy reaper's ~60s granularity
        # never lets an expired token through.
        await db.sessions.create_index(
            [("expires_at", 1)], name="session_ttl", expireAfterSeconds=0
        )
        # One credential record per gsid; the unique index also makes the
        # trust-on-first-use registration race-safe (insert wins exactly once).
        await db.client_secrets.create_index(
            [("gsid", 1)], name="client_secret_gsid", unique=True
        )
        # A compuch.gg account's claim of a gsid (POST /auth/compuch): one per gsid, first wins.
        await db.compuch_claims.create_index(
            [("gsid", 1)], name="compuch_claim_gsid", unique=True
        )

        # --- Follows feed (POST /levels/by-creators): a creator's levels, newest first ---
        await db.levels.create_index([("author_gsid", 1), ("_id", -1)], name="levels_by_gsid", sparse=True)
        await db.levels.create_index([("creators", 1), ("_id", -1)], name="levels_by_discord")

        # --- Drafts: author listing path ---
        await db.pack_drafts.create_index(
            [("author", 1), ("updated_at", -1)], name="drafts_by_author"
        )
        await db.pack_drafts.create_index([("pack_id", 1)], name="drafts_pack_id")

        # --- Pack list sort paths (spec §4.2). All filtered on non-deleted. ---
        await db.packs.create_index(
            [("deleted", 1), ("wilson", -1), ("created_at", -1)], name="packs_toprated"
        )
        await db.packs.create_index(
            [("deleted", 1), ("featured", -1), ("created_at", -1)], name="packs_featured"
        )
        await db.packs.create_index(
            [("deleted", 1), ("created_at", -1)], name="packs_newest"
        )
        await db.packs.create_index(
            [("deleted", 1), ("author", 1), ("created_at", -1)], name="packs_mylevels"
        )

        # --- Map difficulty (api/difficulty.py) ---
        # A client may resend a batch: one row per (player, visit id).
        await db.tries.create_index([("gsid", 1), ("visit_id", 1)], name="tries_visit", unique=True)
        await db.tries.create_index([("players", 1)], name="tries_players")
        await db.level_difficulty.create_index([("code", 1), ("players", 1)], name="difficulty_code", unique=True)
        await db.level_difficulty.create_index([("players", 1), ("rated", 1), ("b", 1)], name="difficulty_skill")
        await db.player_skill.create_index([("gsid", 1)], name="skill_gsid", unique=True)

        # --- Ghosts (api/routes/ghosts.py) ---
        # One kept ghost per player and board; the level's list reads by (code, players).
        await db.ghosts.create_index([("code", 1), ("players", 1), ("board", 1), ("gsid", 1)], name="ghosts_board_player", unique=True)
        await db.ghosts.create_index([("code", 1), ("players", 1), ("seconds", 1)], name="ghosts_level")
        await db.ghosts.create_index([("hash", 1)], name="ghosts_hash")
        await db.ghost_wrs.create_index([("code", 1), ("players", 1), ("board", 1), ("at", 1)], name="ghost_wrs_level")
        await db.ghost_wrs.create_index([("hash", 1)], name="ghost_wrs_hash")

        # --- WR notifications (api/routes/wr.py) ---
        # One row per record (a resent report is the same row); a player's tracked levels by gsid.
        await db.wr_events.create_index([("code", 1), ("players", 1), ("board", 1), ("gsid", 1), ("seconds", 1)], name="wr_events_record", unique=True)
        await db.wr_events.create_index([("code", 1), ("at", -1)], name="wr_events_level")
        await db.wr_track.create_index([("gsid", 1), ("code", 1), ("players", 1)], name="wr_track_player", unique=True)

        # --- Levels posted by code (api/routes/fetch.py) ---
        # The games' claim picks the oldest open job; a finished job is kept a week for the bot and for checks.
        await db.level_fetch_jobs.create_index([("state", 1), ("requested_at", 1)], name="fetch_jobs_open")
        await db.level_fetch_jobs.create_index([("code", 1), ("state", 1)], name="fetch_jobs_code")
        await db.level_fetch_jobs.create_index([("updated_at", 1)], name="fetch_jobs_ttl", expireAfterSeconds=7 * 24 * 3600)
        # The bot's forum queue (cogs/forum_queue.py): game uploads waiting for their post.
        await db.levels.create_index(
            [("forum_pending_since", 1)], name="levels_forum_pending",
            partialFilterExpression={"forum_pending": True},
        )
    except Exception:
        pass
    # Nearly everything looks a level up by its code: a page, a picture, a pack, an upload, a tournament's stagelist.
    # Without this each of those reads every level. Not unique, and on its own: an old doubled code or a database that
    # already has such an index under another name mustn't keep the ones above from being made.
    try:
        await db.levels.create_index([("code", 1)], name="levels_code")
    except Exception as e:
        print(f"[levels] no index on the code: {type(e).__name__}: {e}")
    # The bot asks every few seconds who still needs their Discord name (handlers/data_handler.py, name_seeded_user).
    try:
        await db.users.create_index([("seeded", 1)], name="users_seeded", partialFilterExpression={"seeded": True})
    except Exception as e:
        print(f"[creators] no index on the names to look up: {type(e).__name__}: {e}")
    # One name per creator: two rows would list them twice. On its own, so that rows from
    # before this index can't keep the ones above from being made.
    try:
        await db.users.create_index([("discord_id", 1)], name="users_discord", unique=True)
    except Exception as e:
        print(f"[creators] no unique names: {type(e).__name__}: {e}")
    # What changed since the last look (api/catalog.py).
    try:
        await db.levels.create_index([("changed", 1)], name="levels_changed", sparse=True)
        await db.users.create_index([("changed", 1)], name="users_changed", sparse=True)
        await db[REMOVALS].create_index([("at", 1)], name="removals_at", expireAfterSeconds=REMOVALS_KEPT_DAYS * 24 * 3600)
        await pictures.look(db)
    except Exception as e:
        print(f"[levels] no index on the changes: {type(e).__name__}: {e}")
    # The level-picture art kit lives in the database (api/routes/render_kit.py): unpack it for this run.
    try:
        await load_stored_kit()
    except Exception as e:
        print(f"[render-kit] couldn't load the stored kit: {type(e).__name__}: {e}")
    await warm()
    jobs = [asyncio.create_task(job()) for job in (difficulty_nightly, tidy_pictures, credit_all)]
    yield
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)


app = FastAPI(title="LVLNet API", lifespan=lifespan)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(PyMongoError)
async def database_error(request: Request, exc: PyMongoError):
    """A write refused because the database is full says so (api/storage.py); any other database error stays a 500."""
    if not is_full(exc):
        raise exc
    print(f"[storage] full: {request.method} {request.url.path} couldn't save")
    return JSONResponse({"detail": {"reason": "full", "message": "LVLNet has no room left to save anything right now"}}, 503)


# /auth/steam must be reachable at exactly that path (no extra prefix): every
# route the client calls is unprefixed.
app.include_router(storage_router)
app.include_router(auth_router)
app.include_router(difficulty_router)
app.include_router(ghosts_router)
app.include_router(wr_router)
# before levels: /levels/by-code and /levels/{code}/image live in fetch.py
app.include_router(fetch_router)
app.include_router(render_kit_router)
app.include_router(levels_router)
# drafts BEFORE packs: both live under /packs, and packs' GET /packs/{pack_id}
# would otherwise capture /packs/drafts.
app.include_router(drafts_router)
app.include_router(packs_router)
app.include_router(times_router)
app.include_router(versions_router)