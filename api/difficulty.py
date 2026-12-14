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
  - only a player's first 50 tries on a level count, so one grinder doesn't set a level's rating;
  - a level is "rated" once 5 or more players have tries on it; before that it shows as rough;
  - priors: theta ~ N(0, 1), so a new player sits at average until their tries say otherwise, and a
    player is "established" after 20 tries on 3 levels (until then their own tries-for-you use the
    average); b ~ N(b0, 2^2), where b0 comes from the game's own Attempts and Successes counts that
    the clients send along, so popular levels start close.

What players see (never theta, anywhere):
  - a tier for the typical player (theta 0): under 5 expected tries Easy, 5 to 15 Medium, over 15 Hard;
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

MAX_TRY = 50
MIN_PLAYERS_RATED = 5
ESTABLISHED_TRIES, ESTABLISHED_LEVELS = 20, 3
EASY_BELOW, HARD_ABOVE = 5.0, 15.0
SKILL_WINDOW = (3.0, 15.0)        # For My Skill: levels you'd clear in about 3 to 15 tries
THETA_SD, B_SD = 1.0, 2.0
LAMBDA0, LAMBDA_SD = 0.3, 1.0
ITERATIONS = 60                   # 40 reach the best fit on made-up data (2 s for 136k tries)
MAX_STEP = 1.0
B_LIMIT = 9.0
EXPECTED_CAP = 300                # tries summed exactly before the tail is closed off
FIT_HOUR_UTC = 4


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def seed_b(attempts, successes):
    """The level's starting difficulty from the game's own counts: the share of all tries that cleared,
    read as one average player's first try. None without counts."""
    if not attempts or attempts <= 0:
        return None
    s = min(max(successes or 0, 0), attempts)
    rate = (s + 1.0) / (attempts + 2.0)
    return max(-B_LIMIT, min(B_LIMIT, -math.log(rate / (1.0 - rate))))


def expected_tries(theta: float, b: float, lam: float) -> float:
    """Expected tries to the first clear from try 1, with the learning term."""
    survive, total = 1.0, 0.0
    p = 0.0
    for k in range(1, EXPECTED_CAP + 1):
        total += survive
        p = _sigmoid(theta - b + lam * math.log(k))
        survive *= 1.0 - p
        if survive < 1e-6:
            return total
    return total + survive / max(p, 1e-6)


def tier(expected: float) -> str:
    if expected < EASY_BELOW:
        return "easy"
    if expected <= HARD_ABOVE:
        return "medium"
    return "hard"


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
    """observations: (player index, level index, ln k, cleared 0/1). b0: each level's prior mean.
    Returns (theta list, b list, lambda)."""
    theta = [0.0] * n_players
    b = list(b0)
    lam = LAMBDA0
    inv_t, inv_b, inv_l = 1.0 / THETA_SD ** 2, 1.0 / B_SD ** 2, 1.0 / LAMBDA_SD ** 2
    for _ in range(ITERATIONS):
        # The players' skills against the levels as they stand.
        g_t = [0.0] * n_players
        h_t = [0.0] * n_players
        for p, l, lk, y in observations:
            q = _sigmoid(theta[p] - b[l] + lam * lk)
            g_t[p] += y - q
            h_t[p] += q * (1.0 - q)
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
        for p, l, lk, y in observations:
            q = _sigmoid(theta[p] - b[l] + lam * lk)
            r = y - q
            w = q * (1.0 - q)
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


def build(rows):
    """From stored visit rows (1 player) to the fit's inputs and the counts shown with the result."""
    players, levels = {}, {}
    seeds = {}
    obs = []
    per_level_players = {}
    per_level_tries = {}
    per_player_tries = {}
    per_player_levels = {}
    for row in rows:
        gsid, code = row["gsid"], row["code"]
        attempts = row.get("attempts")
        if attempts and attempts > seeds.get(code, (0, 0))[0]:
            seeds[code] = (attempts, row.get("successes") or 0)
        before = max(0, int(row.get("before") or 0))
        tries = int(row.get("tries") or 0)
        clears = set(row.get("clears") or [])
        counted = 0
        p = l = None
        for i in range(1, tries + 1):
            k = before + i
            if k > MAX_TRY:
                break
            if p is None:
                p = players.setdefault(gsid, len(players))
                l = levels.setdefault(code, len(levels))
            obs.append((p, l, math.log(k), 1 if i in clears else 0))
            counted += 1
        if counted:
            per_level_players.setdefault(code, set()).add(gsid)
            per_level_tries[code] = per_level_tries.get(code, 0) + counted
            per_player_tries[gsid] = per_player_tries.get(gsid, 0) + counted
            per_player_levels.setdefault(gsid, set()).add(code)
    b0 = [0.0] * len(levels)
    for code, l in levels.items():
        s = seeds.get(code)
        seeded = seed_b(*s) if s else None
        b0[l] = seeded if seeded is not None else 0.0
    return {
        "players": players, "levels": levels, "obs": obs, "b0": b0,
        "level_players": {c: len(s) for c, s in per_level_players.items()},
        "level_tries": per_level_tries,
        "player_tries": per_player_tries,
        "player_levels": {g: len(s) for g, s in per_player_levels.items()},
    }


async def run_fit() -> dict:
    """Reads every 1-player visit, fits, and replaces the stored results. Returns a summary."""
    started = time.monotonic()
    rows = await db.tries.find(
        {"players": 1},
        {"_id": 0, "gsid": 1, "code": 1, "before": 1, "tries": 1, "clears": 1, "attempts": 1, "successes": 1},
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
        "lambda": lam, "observations": len(data["obs"]), "levels": len(level_docs),
        "rated": sum(1 for d in level_docs if d["rated"]), "players": len(player_docs),
        "seconds": round(time.monotonic() - started, 2), "fitted_at": now,
    }
    await db.difficulty_meta.replace_one({"_id": "fit"}, {"_id": "fit", **summary}, upsert=True)
    logger.info("difficulty fit: %s", {k: v for k, v in summary.items() if k != "fitted_at"})
    return summary


async def current_lambda() -> float:
    meta = await db.difficulty_meta.find_one({"_id": "fit"})
    return float(meta["lambda"]) if meta and "lambda" in meta else LAMBDA0


async def nightly():
    """Fits once a night at FIT_HOUR_UTC, and soon after a start when the last fit is over 26 h old.
    One web process runs it; the lock document keeps two from overlapping."""
    await asyncio.sleep(60)
    while True:
        try:
            meta = await db.difficulty_meta.find_one({"_id": "fit"})
            last = meta.get("fitted_at") if meta else None
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if last is None or now - last > timedelta(hours=26) or (now.hour == FIT_HOUR_UTC and now - last > timedelta(hours=20)):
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
