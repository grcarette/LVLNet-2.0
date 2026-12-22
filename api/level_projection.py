"""Shared MongoDB aggregation stages for resolving a `levels` document into the
client-facing read shape (creators resolved to {id, username}, plus a thumbnail
URL when the level has a stored thumbnail).

Kept in its own module so both the level routes and the pack-scoped level
resolver in the packs router can reuse it without creating an import cycle
between those two route modules.
"""


def _fold(name) -> dict:
    return {"$toLower": {"$trim": {"input": {"$ifNull": [name, ""]}}}}


def _show_author() -> dict:
    """Whether the in-game author is listed too: when no Discord creator has a name to show, or when one of them
    has none yet (an ID the bot hasn't registered in `users`) and the author isn't among the named ones."""
    names = {
        "$filter": {
            "input": {"$map": {"input": "$creator_objects", "as": "u", "in": _fold("$$u.username")}},
            "as": "n",
            "cond": {"$ne": ["$$n", ""]},
        }
    }
    linked = {"$cond": [{"$isArray": "$creators"}, {"$setUnion": ["$creators", []]}, []]}
    return {
        "$let": {
            "vars": {"names": names, "linked": linked},
            "in": {
                "$or": [
                    {"$eq": [{"$size": "$$names"}, 0]},
                    {
                        "$and": [
                            {"$lt": [{"$size": "$$names"}, {"$size": "$$linked"}]},
                            {"$not": [{"$in": [_fold("$author_name"), "$$names"]}]},
                        ]
                    },
                ]
            },
        }
    }


def creator_lookup_stages() -> list:
    """$lookup + $project stages that turn a raw `levels` document into the read
    shape the level endpoints return.

    Creators are resolved two ways:
      * discord creators: the int discord_ids in `creators`, joined to `users`.
      * a gsid author (game-created levels): surfaced from `author_gsid` /
        `author_name` as a single {id, username} entry, so a game-created level
        still shows a human creator name without a Discord account.

    A level posted by code has both, for the same person (often under two different names), so
    the in-game author is left out once Discord creators are named (see _show_author).

    A third kind, an organizer's hidden upload credited by name only, gives
    {id: null, username: author_name}.

    `hidden`, `thumbnailUrl` and `imageUrl` are *additive* fields; older clients that don't
    map them simply ignore them. These stages do NOT filter on `hidden` — each
    caller adds its own $match (e.g. the discovery endpoints keep excluding
    hidden; the pack-scoped resolver intentionally does not).
    """
    return [
        {
            "$lookup": {
                "from": "users",
                "localField": "creators",
                "foreignField": "discord_id",
                "as": "creator_objects",
            }
        },
        {
            "$project": {
                "_id": 0,
                "name": 1,
                "code": 1,
                "imgur_url": 1,
                "mode": 1,
                "tournament_legal": 1,
                "hidden": {"$ifNull": ["$hidden", False]},
                "under_review": {"$ifNull": ["$under_review", False]},
                "thumbnailUrl": {
                    "$cond": [
                        {"$ifNull": ["$thumbnail", False]},
                        {"$concat": ["/levels/", "$code", "/thumbnail"]},
                        None,
                    ]
                },
                # A level posted by code or uploaded from the game has its full picture stored (api/routes/fetch.py); Imgur levels: null.
                "imageUrl": {
                    "$cond": [
                        {"$ifNull": ["$image", False]},
                        {"$concat": ["/levels/", "$code", "/image"]},
                        None,
                    ]
                },
                "creators": {
                    "$concatArrays": [
                        {
                            "$map": {
                                "input": "$creator_objects",
                                "as": "user",
                                "in": {
                                    "id": "$$user.discord_id",
                                    "username": "$$user.username",
                                },
                            }
                        },
                        {
                            "$cond": [
                                _show_author(),
                                {
                                    "$cond": [
                                        {"$ifNull": ["$author_gsid", False]},
                                        [
                                            {
                                                "id": "$author_gsid",
                                                "username": {
                                                    "$ifNull": ["$author_name", "Player"]
                                                },
                                            }
                                        ],
                                        # A named author without a gsid or a Discord ID: an
                                        # organizer's hidden upload (POST /levels/hidden) whose
                                        # author has no Discord account the site knows.
                                        {
                                            "$cond": [
                                                {"$ifNull": ["$author_name", False]},
                                                [{"id": None, "username": "$author_name"}],
                                                [],
                                            ]
                                        },
                                    ]
                                },
                                [],
                            ]
                        },
                    ]
                },
            }
        },
    ]