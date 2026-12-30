"""Posts the levels players upload from the game (POST /levels/from-game) to the level forum, and takes posts down.

A public upload from the game is stored with forum_pending, and LVLNet draws its picture from the file that came
along, or has a Barnyard player's game fetch it (api/routes/fetch.py). Every POLL_SECONDS this takes the waiting
levels whose picture is done or failed, or that have waited PICTURE_WAIT_MINUTES (no Barnyard player was online),
and posts each one once: with LVLNet's picture, else the game's own thumbnail, else just its code.

An unlisted (hidden) upload is never posted: its author gives the code to whoever should have it, such as a
tournament organizer. Nor is a level whose author, as the game reports it, isn't the player who uploaded it.

A level its author deleted or unpublished in the game leaves its posts in `forum_removals` (api/forum.py): they are
deleted here, and tried again for REMOVAL_TRIES passes when Discord doesn't do it.
"""
from datetime import datetime, timedelta, timezone

from discord.ext import commands, tasks

from api import pictures

POLL_SECONDS = 5     # each pass is a look at two small indexed or tiny lists
NAMES_EVERY = 12     # ... and every so many passes, one at the names
PICTURE_WAIT_MINUTES = 20
BATCH = 5            # posts per pass at most, so a burst of uploads can't stall the bot
REMOVAL_TRIES = 8
WHYS = {
    "deleted": "its author deleted it in the game.",
    "hidden": "its author unpublished it in the game.",
    "wrong_author": "the game says another player made it than the one who uploaded it.",
}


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
        self.removals = bot.dh.db["forum_removals"]
        self.passes = 0
        self.poll.start()

    def cog_unload(self):
        self.poll.cancel()

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self):
        steps = [self.post_waiting, self.remove_waiting]
        if self.passes % NAMES_EVERY == 0:
            steps.append(self.name_creators)
        self.passes += 1
        for step in steps:
            try:
                await step()
            except Exception as e:  # one bad pass must not stop the loop
                print(f"[forum queue] {type(e).__name__}: {e}")

    async def name_creators(self):
        for _ in range(BATCH):
            if await self.bot.dh.name_seeded_user() is None:
                return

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
                projection={"image.data": 0, "thumbnail.data": 0},
            )
            if level is None:
                break
            await self.post(level)
            posted += 1
        return posted

    async def remove_waiting(self, now=None):
        """Take down up to BATCH levels' posts. What Discord doesn't delete is tried again, later each time."""
        now = now or datetime.now(timezone.utc)
        for _ in range(BATCH):
            entry = await self.removals.find_one({"next_at": {"$lte": now}}, sort=[("next_at", 1)])
            if entry is None:
                return
            tries = entry.get("tries", 0) + 1
            # Set back first: should the bot stop half way, the rest is still there next time.
            await self.removals.update_one({"_id": entry["_id"]}, {"$set": {"tries": tries, "next_at": now + timedelta(minutes=tries * tries)}})
            if entry.get("legal") and tries == 1:
                await self.bot.logh.log_left_pool(entry.get("name"), entry["code"], WHYS.get(entry.get("why"), entry.get("why")))
            left = await self.bot.lh.delete_posts(entry["posts"])
            if left and tries < REMOVAL_TRIES:
                await self.removals.update_one({"_id": entry["_id"]}, {"$set": {"posts": left}})
            else:
                if left:
                    print(f"[forum queue] {entry['code']}: gave up on {len(left)} forum post(s)")
                await self.removals.delete_one({"_id": entry["_id"]})

    async def post(self, level):
        code = level["code"]
        picture, filename = None, None
        for kind in ("image", "thumbnail"):
            found = await pictures.load(self.bot.dh.db, code, kind) if level.get(kind) else None
            if found:
                picture, filename = found[0], f"{code}.{'jpg' if found[1] == 'image/jpeg' else 'png'}"
                break
        mode = level.get("mode") or "party"
        level_data = {"code": code, "imgur_url": level.get("imgur_url") or "", "name": level.get("name") or code, "creators": [], "mode": mode}
        names = [await self.bot.dh.get_username(creator) for creator in level.get("creators") or []]
        author = ", ".join(names) or level.get("author_name") or "a player"
        await self.bot.lh.post_level_to_forum(level_data, author, mode, image=picture, filename=filename)


async def setup(bot):
    await bot.add_cog(ForumQueue(bot))
