"""Taking a level's forum posts down again.

Only the bot can talk to Discord. So when a level goes (its author deleted it in the game) or isn't public any more,
its posts are handed over in `forum_removals`, and the bot removes them (cogs/forum_queue.py). A tournament legal
level goes in there without a post too: the bot says in its log channel that it left the pool.
"""
from datetime import datetime, timezone

from .db import db

POST_FIELDS = ("forum_posts", "forum_post_id", "forum_posted_at")      # what a posted level carries


def posts_of(level: dict) -> list:
    """The level's forum threads. Levels from before the posts were mirrored have a single `forum_post_id`."""
    posts = level.get("forum_posts")
    if posts is None:
        legacy = level.get("forum_post_id")
        posts = [{"thread_id": legacy}] if legacy else []
    return [p for p in posts if p.get("thread_id")]


async def take_down(level: dict, why: str) -> int:
    """Hands the level's forum posts to the bot. why: "deleted", "hidden" or "wrong_author". How many there are."""
    posts = posts_of(level)
    legal = bool(level.get("tournament_legal"))
    if posts or legal:
        now = datetime.now(timezone.utc)
        await db.forum_removals.insert_one({
            "code": level["code"], "name": level.get("name") or "", "why": why, "legal": legal,
            "posts": posts, "at": now, "next_at": now, "tries": 0,
        })
    return len(posts)
