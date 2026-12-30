"""Map difficulty from CompUCH players' challenge tries (CompUCH CHALLENGE_PLAN.md 1b).

Every CompUCH player's client sends one row per level visit (POST /tries): the level, the player
count, how many tries they had made on it before, the tries in this visit and which of them cleared.
Once a night this module fits, for 1-player runs:

    P(clear on try k) = sigmoid(theta_player - b_level + lambda * ln k)

theta is the player's skill, b the level's difficulty, lambda how much later tries improve (one
value for everyone). It is the Elo/IRT model, fitted as a whole each night by Newton steps on the
log-posterior, in plain Python (no numpy on the server). The players' skills and the levels'
difficulties are stepped in turn, each against the other's newest values: stepping both at once
overshoots and settles into a two-step bounce far from the best fit (seen on made-up data).

Guards against bad data:
  - a player's tries on a level count only up to their first clear, and only the first 1000 of them. What
    comes after a clear is speedrunning: hundreds of restarts that would make an easy level look hard and
    its player weak, or repeated wins that would make a hard one look easy;
  - tries made before the first ones sent here may hold a clear nobody told us of, so that player's
    tries on that level don't count;
  - a level is "rated" once 5 or more players have tries on it; before that it shows as rough;
  - priors: theta ~ N(0, 1), so a new player sits at average until their tries say otherwise, and a
    player is "established" after 20 tries on 3 levels (until then their own tries-for-you use the
    average); b ~ N(b0, 2^2), where b0 comes from what the game itself counts for the level and the
    clients send along (guess_tries), so popular levels start close.

What players see (never theta, anywhere):
  - a tier for the typical player (theta 0), by expected tries (the owner's numbers, 2026-12-30): under 20
    Easy, to 200 Medium, to 600 Hard, over that Extreme;
  - "about N tries for you": the expected number of tries to the first clear, from a fresh start, at
    the player's theta.
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

from .db import db

logger = logging.getLogger("lvlnet.difficulty")

MAX_TRY = 1000                    # telling 200 tries from 600 needs more than the first 50
MIN_PLAYERS_RATED = 5
ESTABLISHED_TRIES, ESTABLISHED_LEVELS = 20, 3
EASY_BELOW, HARD_ABOVE, EXTREME_ABOVE = 20.0, 200.0, 600.0
SKILL_WINDOW = (3.0, 15.0)        # For My Skill: levels you'd clear in about 3 to 15 tries
THETA_SD, B_SD = 1.0, 2.0
LAMBDA0, LAMBDA_SD = 0.3, 1.0
ITERATIONS = 60                   # 40 reach the best fit on made-up data (2 s for 136k tries)
MAX_STEP = 1.0
B_LIMIT = 9.0
EXPECTED_CAP = 20_000             # tries added up before the tail is closed off
FIT_HOUR_UTC = 4
RULES = 3                         # one more when the fit or what it counts changes: the ratings are then made again at the next start

# The guess from the game's own counts. How many tries a first clear takes, by the share of a level's players
# who finish it: ln(tries) = CURVE_A + CURVE_B * logit(share). Fitted 2026-12-30 on 304 levels with about one
# clear per finisher, where tries / clears is just that number; it is right within a factor 3 for two levels in
# three. The same numbers are in Barnyard's Recommender.cs (Hardness).
CURVE_A, CURVE_B, CURVE_SPREAD = 4.54, -1.21, 3.0
GUESS_TRIES, GUESS_PLAYERS = 25, 5
CROWD_PLAYS = 300


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def players_of(share, tried=0, plays=0):
    """About how many players the game's finish share is over. The game counts players only since some update,
    so its count can be far too low: the share itself says more (0.6364 takes at least 11), as do the plays
    (about 10 a player)."""
    least = next((n for n in range(1, 400) if abs(round(share * n) / n - share) < 6e-5), 400)
    return max(least, tried or 0, (plays or 0) / 10.0)


def _guess(attempts, successes, share, tried=0, plays=0):
    attempts = attempts or 0
    if attempts < GUESS_TRIES:
        return None
    clears = min(max(successes or 0, 0), attempts)
    share = min(max(share, 0.0), 1.0)
    n = players_of(share, tried, plays)
    finishers = max(1.0, share * n)
    counted = (attempts + 2.0) / (clears + 1.0)
    once = clears <= 1.5 * finishers + 0.5
    if n < GUESS_PLAYERS:
        return counted if once else None
    f = (share * n + 1.0) / (n + 2.0)
    curve = math.exp(CURVE_A + CURVE_B * math.log(f / (1.0 - f)))
    if once:
        return min(counted, CURVE_SPREAD * curve)      # one player's restarts can still hide in the tries
    return max(1.0, min(curve, attempts / finishers))


def guess_tries(attempts, successes, share, tried=0, plays=0):
    """How many tries a first clear takes, from the game's own counts; None when they say too little.

    With about one clear per finisher nobody played on after winning, and tries / clears is the answer.
    Otherwise those two are mostly about speedrunners, and the share of players who finish stands in for them.

    A level with many plays had a casual crowd (the developers featured it, say), far weaker than the players
    difficulty is meant for: that few of them finish says nothing. Only when even they find it easy, it is."""
    tries = _guess(attempts, successes, share, tried, plays)
    return None if tries is not None and (plays or 0) >= CROWD_PLAYS and tries >= EASY_BELOW else tries


def start_b(counts, lam: float):
    """A level's starting difficulty from the game's counts (attempts, successes, share, tried, plays), or None."""
    attempts, successes, share, tried, plays = counts
    if share is None:       # clients before 1.0.8 send only the tries and clears
        tries = (attempts + 2.0) / (min(max(successes or 0, 0), attempts) + 1.0) if attempts else None
    else:
        tries = guess_tries(attempts, successes, share, tried, plays)
    return None if tries is None else max(-B_LIMIT, min(B_LIMIT, gap_for(tries, lam)))


def _steps(tries: int):
    """Tries 1 to `tries` as (first, last) runs: one by one up to 20, then in runs of about 5%, over which ln k hardly moves."""
    k = 1
    while k <= tries:
        last = min(tries, k + max(1, k // 20) - 1)
        yield k, last
        k = last + 1


STEPS = [(math.log((a + z) / 2.0), z - a + 1) for a, z in _steps(EXPECTED_CAP)]


def expected_tries(theta: float, b: float, lam: float) -> float:
    """Expected tries to the first clear from try 1, with the learning term."""
    survive, total = 1.0, 0.0
    p = 0.0
    for lk, n in STEPS:
        p = max(_sigmoid(theta - b + lam * lk), 1e-9)
        left = survive * (1.0 - p) ** n
        total += (survive - left) / p
        survive = left
        if survive < 1e-6:
            return total
    return total + survive / p


def tier(expected: float) -> str:
    if expected < EASY_BELOW:
        return "easy"
    if expected <= HARD_ABOVE:
        return "medium"
    return "hard" if expected <= EXTREME_ABOVE else "extreme"


def gap_for(expected_target: float, lam: float) -> float:
    """The b - theta at which a player expects `expected_target` tries (expected rises with the gap)."""
    lo, hi = -15.0, 15.0
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if expected_tries(0.0, mid, lam) < expected_target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def fit(observations, n_players, n_levels, b0):
    """observations: (player index, level index, ln k, tries, clears), a run of tries with about the same k in one. b0: each level's prior mean.
    Returns (theta list, b list, lambda)."""
    theta = [0.0] * n_players
    b = list(b0)
    lam = LAMBDA0
    inv_t, inv_b, inv_l = 1.0 / THETA_SD ** 2, 1.0 / B_SD ** 2, 1.0 / LAMBDA_SD ** 2
    for _ in range(ITERATIONS):
        # The players' skills against the levels as they stand.
        g_t = [0.0] * n_players
        h_t = [0.0] * n_players
        for p, l, lk, n, y in observations:
            q = _sigmoid(theta[p] - b[l] + lam * lk)
            g_t[p] += y - n * q
            h_t[p] += n * q * (1.0 - q)
        biggest = 0.0
        for p in range(n_players):
            step = (g_t[p] - theta[p] * inv_t) / (h_t[p] + inv_t)
            step = max(-MAX_STEP, min(MAX_STEP, step))
            theta[p] += step
            biggest = max(biggest, abs(step))
        # Then the levels and the learning term against the new skills.
        g_b = [0.0] * n_levels
        h_b = [0.0] * n_levels
        g_l = h_l = 0.0
        for p, l, lk, n, y in observations:
            q = _sigmoid(theta[p] - b[l] + lam * lk)
            r = y - n * q
            w = n * q * (1.0 - q)
            g_b[l] -= r
            h_b[l] += w
            g_l += r * lk
            h_l += w * lk * lk
        for l in range(n_levels):
            step = (g_b[l] - (b[l] - b0[l]) * inv_b) / (h_b[l] + inv_b)
            step = max(-MAX_STEP, min(MAX_STEP, step))
            b[l] = max(-B_LIMIT, min(B_LIMIT, b[l] + step))
            biggest = max(biggest, abs(step))
        step = (g_l - (lam - LAMBDA0) * inv_l) / (h_l + inv_l)
        lam += max(-MAX_STEP, min(MAX_STEP, step))
        # Moving every skill and every difficulty by the same amount changes no prediction, only the
        # priors, so the steps above crawl along that line: take the best such move in one go.
        if n_players or n_levels:
            shift = -(sum(theta) * inv_t + sum(b[l] - b0[l] for l in range(n_levels)) * inv_b) / (n_players * inv_t + n_levels * inv_b)
            theta = [t + shift for t in theta]
            b = [max(-B_LIMIT, min(B_LIMIT, x + shift)) for x in b]
            biggest = max(biggest, abs(shift))
        if biggest < 1e-4:
            break
    return theta, b, lam


def _when(row) -> float:
    at = row.get("at")
    if at:
        return float(at)
    got = row.get("received_at")
    return got.timestamp() if got is not None else 0.0


def first_clears(rows):
    """What counts of each player's visits to each level: {(player, level): [(first try, last try, cleared 0/1)]}, up to
    the first clear and MAX_TRY. Visits with friends show whether the level was already cleared, but don't count
    themselves (difficulty is for 1 player)."""
    visits = {}
    for row in rows:
        visits.setdefault((row["gsid"], row["code"]), []).append(row)
    out = {}
    for key, theirs in visits.items():
        theirs.sort(key=_when)
        made, kept = 0, []
        for row in theirs:
            if int(row.get("before") or 0) > made or made >= MAX_TRY:
                break       # tries we were never told of: they may have cleared it
            tries = int(row.get("tries") or 0)
            clears = [c for c in row.get("clears") or [] if 1 <= c <= tries]
            last = made + (min(clears) if clears else tries)
            if row.get("players", 1) == 1 and last > made:
                kept.append((made + 1, min(last, MAX_TRY), 1 if clears and last <= MAX_TRY else 0))
            made += tries
            if clears:
                break
        if kept:
            out[key] = kept
    return out


def _runs(first: int, last: int, cleared: int):
    """One visit's tries as the fit's (ln k, tries, clears), the clear on its own."""
    fails = last - cleared
    for a, z in _steps(fails):
        a = max(a, first)
        if a <= z:
            yield math.log((a + z) / 2.0), z - a + 1, 0
    if cleared:
        yield math.log(last), 1, 1


def build(rows):
    """From stored visit rows to the fit's inputs and the counts shown with the result."""
    players, levels = {}, {}
    seeds = {}
    obs = []
    per_level_players = {}
    per_level_tries = {}
    per_player_tries = {}
    per_player_levels = {}
    for row in rows:
        attempts = row.get("attempts")
        if attempts:
            # The counts with the share of finishers win over those without, then the newest (the highest).
            rank = (row.get("finish") is not None, attempts)
            if rank > seeds.get(row["code"], ((False, 0), None))[0]:
                seeds[row["code"]] = (rank, (attempts, row.get("successes") or 0, row.get("finish"), row.get("tried") or 0, row.get("plays") or 0))
    for (gsid, code), visits in first_clears(rows).items():
        p = players.setdefault(gsid, len(players))
        l = levels.setdefault(code, len(levels))
        n = 0
        for first, last, cleared in visits:
            n += last - first + 1
            obs.extend((p, l, lk, tries, y) for lk, tries, y in _runs(first, last, cleared))
        per_level_players.setdefault(code, set()).add(gsid)
        per_level_tries[code] = per_level_tries.get(code, 0) + n
        per_player_tries[gsid] = per_player_tries.get(gsid, 0) + n
        per_player_levels.setdefault(gsid, set()).add(code)
    # A level the counts say nothing about starts as an average one (at 0 it would start as one of about 2 tries).
    seeded = {l: start_b(seeds[code][1], LAMBDA0) for code, l in levels.items() if code in seeds}
    known = [b for b in seeded.values() if b is not None]
    average = sum(known) / len(known) if known else 0.0
    b0 = [average if seeded.get(l) is None else seeded[l] for l in range(len(levels))]
    return {
        "players": players, "levels": levels, "obs": obs, "b0": b0,
        "level_players": {c: len(s) for c, s in per_level_players.items()},
        "level_tries": per_level_tries,
        "player_tries": per_player_tries,
        "player_levels": {g: len(s) for g, s in per_player_levels.items()},
    }


VISIT_FIELDS = {"_id": 0, "gsid": 1, "code": 1, "players": 1, "before": 1, "tries": 1, "clears": 1, "at": 1, "received_at": 1,
                "attempts": 1, "successes": 1, "finish": 1, "tried": 1, "plays": 1}


async def run_fit() -> dict:
    """Reads every visit, fits, and replaces the stored results. Returns a summary."""
    started = time.monotonic()
    rows = await db.tries.find(
        {}, VISIT_FIELDS,
    ).to_list(length=None)
    data = build(rows)
    theta, b, lam = await asyncio.to_thread(
        fit, data["obs"], len(data["players"]), len(data["levels"]), data["b0"]
    )
    now = datetime.now(timezone.utc)
    level_docs = []
    for code, l in data["levels"].items():
        n_players = data["level_players"].get(code, 0)
        expected = expected_tries(0.0, b[l], lam)
        level_docs.append({
            "code": code, "players": 1, "b": b[l], "expected": expected, "tier": tier(expected),
            "rated": n_players >= MIN_PLAYERS_RATED, "n_players": n_players,
            "n_tries": data["level_tries"].get(code, 0), "fitted_at": now,
        })
    player_docs = []
    for gsid, p in data["players"].items():
        n_tries = data["player_tries"].get(gsid, 0)
        n_levels = data["player_levels"].get(gsid, 0)
        player_docs.append({
            "gsid": gsid, "theta": theta[p], "n_tries": n_tries, "n_levels": n_levels,
            "established": n_tries >= ESTABLISHED_TRIES and n_levels >= ESTABLISHED_LEVELS,
            "fitted_at": now,
        })
    # Replace the results: write the new ones, then remove whatever this fit didn't produce.
    for doc in level_docs:
        await db.level_difficulty.replace_one({"code": doc["code"], "players": 1}, doc, upsert=True)
    for doc in player_docs:
        await db.player_skill.replace_one({"gsid": doc["gsid"]}, doc, upsert=True)
    await db.level_difficulty.delete_many({"players": 1, "fitted_at": {"$lt": now}})
    await db.player_skill.delete_many({"fitted_at": {"$lt": now}})
    summary = {
        "lambda": lam, "observations": sum(o[3] for o in data["obs"]), "levels": len(level_docs),
        "rated": sum(1 for d in level_docs if d["rated"]), "players": len(player_docs),
        "seconds": round(time.monotonic() - started, 2), "fitted_at": now, "rules": RULES,
    }
    await db.difficulty_meta.replace_one({"_id": "fit"}, {"_id": "fit", **summary}, upsert=True)
    logger.info("difficulty fit: %s", {k: v for k, v in summary.items() if k != "fitted_at"})
    return summary


async def current_lambda() -> float:
    meta = await db.difficulty_meta.find_one({"_id": "fit"})
    return float(meta["lambda"]) if meta and "lambda" in meta else LAMBDA0


async def nightly():
    """Fits once a night at FIT_HOUR_UTC, and soon after a start when the last fit is over 26 h old or
    was made by other rules.
    One web process runs it; the lock document keeps two from overlapping."""
    await asyncio.sleep(60)
    while True:
        try:
            meta = await db.difficulty_meta.find_one({"_id": "fit"})
            last = meta.get("fitted_at") if meta else None
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if last is None or meta.get("rules") != RULES or now - last > timedelta(hours=26) or (now.hour == FIT_HOUR_UTC and now - last > timedelta(hours=20)):
                lock = await db.difficulty_meta.find_one_and_update(
                    {"_id": "lock", "$or": [{"until": {"$lt": now}}, {"until": {"$exists": False}}]},
                    {"$set": {"until": now + timedelta(hours=1)}},
                )
                if lock is None:
                    try:
                        await db.difficulty_meta.insert_one({"_id": "lock", "until": now + timedelta(hours=1)})
                        lock = True
                    except Exception:
                        lock = None
                if lock is not None:
                    try:
                        await run_fit()
                    finally:
                        await db.difficulty_meta.update_one({"_id": "lock"}, {"$set": {"until": now}})
        except Exception:
            logger.exception("nightly difficulty fit failed")
        await asyncio.sleep(15 * 60)
