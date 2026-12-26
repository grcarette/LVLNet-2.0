"""Posts the levels players upload from the game (POST /levels/from-game) to the level forum.

A public upload from the game is stored with forum_pending, and LVLNet has a Barnyard player's game fetch it
so it can draw its picture (api/routes/fetch.py). Every POLL_SECONDS this takes the waiting levels whose
picture is done or failed, or that have waited PICTURE_WAIT_MINUTES (no Barnyard player was online), and
posts each one once: with LVLNet's picture, else the game's own thumbnail, else just its code.

An unlisted (hidden) upload is never posted: its author gives the code to whoever should have it, such as a
tournament organizer. Nor is a level whose author, as the game reports it, isn't the player who uploaded it
(the upload route clears forum_pending then).
"""
from datetime import datetime, timedelta, timezone

from discord.ext import commands, tasks

POLL_SECONDS = 30
PICTURE_WAIT_MINUTES = 20
BATCH = 5            # posts per pass at most, so a burst of uploads can't stall the bot


def ready_query(now):
    """The levels waiting for their post whose picture is settled, or that have waited long enough."""
    return {
        "forum_pending": True,
        "hidden": {"$ne": True},
        "$or": [
            {"picture_state": {"$ne": "queued"}},
            {"forum_pending_since": {"$lt": now - timedelta(minutes=PICTURE_WAIT_MINUTES)}},
        ],
    }


class ForumQueue(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.levels = bot.dh.level_collection
        self.poll.start()

    def cog_unload(self):
        self.poll.cancel()

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self):
        try:
            await self.post_waiting()
        except Exception as e:  # one bad pass must not stop the loop
            print(f"[forum queue] {type(e).__name__}: {e}")

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    async def post_waiting(self, now=None):
        """Post up to BATCH waiting levels. Each is taken off the queue before it is posted (atomically, so
        two bots can't both post it), so a failure skips it rather than posting it again and again."""
        now = now or datetime.now(timezone.utc)
        posted = 0
        while posted < BATCH:
            level = await self.levels.find_one_and_update(
                ready_query(now),
                {"$set": {"forum_pending": False, "forum_posted_at": now}},
                sort=[("forum_pending_since", 1)],
            )
            if level is None:
                break
            await self.post(level)
            posted += 1
        return posted

    async def post(self, level):
        code = level["code"]
        picture, filename = None, None
        if level.get("image"):
            picture, filename = bytes(level["image"]["data"]), f"{code}.jpg"
        elif level.get("thumbnail"):
            jpeg = level["thumbnail"].get("content_type") == "image/jpeg"
            picture, filename = bytes(level["thumbnail"]["data"]), f"{code}.{'jpg' if jpeg else 'png'}"
        mode = level.get("mode") or "party"
        level_data = {"code": code, "imgur_url": "", "name": level.get("name") or code, "creators": [], "mode": mode}
        author = level.get("author_name") or "a player"
        await self.bot.lh.post_level_to_forum(level_data, author, mode, image=picture, filename=filename)


async def setup(bot):
    await bot.add_cog(ForumQueue(bot))
