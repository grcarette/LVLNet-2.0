"""Map difficulty from CompUCH players' challenge tries (CompUCH CHALLENGE_PLAN.md 1b).

Every CompUCH player's client sends one row per level visit (POST /tries): the level, the player
count, how many tries they had made on it before, the tries in this visit and which of them cleared.
Once a night this module fits, for 1-player runs:

    P(clear on try k) = sigmoid(theta_player - b_level + lambda * ln k)

theta is the player's skill, b the level's difficulty, lambda how much later tries improve (one
value for everyone). It is the Elo/IRT model, fitted as a whole each night by Newton steps on the
log-posterior. The players' skills and the levels'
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
import bisect
import functools
import itertools
import logging
import math
import time
from array import array
from datetime import datetime, timedelta, timezone

import numpy as np
from pymongo import ReplaceOne

from .db import db
from .memo import Memo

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


@functools.lru_cache(maxsize=20_000)      # every client asks with the same counts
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


CHUNK = 500_000         # rows worked on at a time: a few milliseconds, so the requests get their turn


def fit(p, l, lk, n, y, n_players, n_levels, b0):
    """One row of the arrays for each run of tries with about the same k: the player's index, the level's, ln k, the
    tries and the clears among them. b0: each level's prior mean. Returns (theta, b, lambda)."""
    theta = np.zeros(n_players)
    b0 = np.asarray(b0, dtype=float)
    b = b0.copy()
    lam = LAMBDA0
    inv_t, inv_b, inv_l = 1.0 / THETA_SD ** 2, 1.0 / B_SD ** 2, 1.0 / LAMBDA_SD ** 2

    def rows():
        """(the rows' slice, what each says beyond the prediction, its weight), as things stand."""
        for at in range(0, len(p), CHUNK):
            part = slice(at, at + CHUNK)
            q = 1.0 / (1.0 + np.exp(b[l[part]] - theta[p[part]] - lam * lk[part]))
            expected = n[part] * q
            yield part, y[part] - expected, expected * (1.0 - q)

    for _ in range(ITERATIONS):
        # The players' skills against the levels as they stand.
        g, h = np.zeros(n_players), np.zeros(n_players)
        for part, r, w in rows():
            g += np.bincount(p[part], r, n_players)
            h += np.bincount(p[part], w, n_players)
        step = np.clip((g - theta * inv_t) / (h + inv_t), -MAX_STEP, MAX_STEP)
        theta = theta + step
        biggest = np.abs(step).max(initial=0.0)
        # Then the levels and the learning term against the new skills.
        g, h = np.zeros(n_levels), np.zeros(n_levels)
        g_l = h_l = 0.0
        for part, r, w in rows():
            g -= np.bincount(l[part], r, n_levels)
            h += np.bincount(l[part], w, n_levels)
            g_l += float(r @ lk[part])
            h_l += float((w * lk[part]) @ lk[part])
        step = np.clip((g - (b - b0) * inv_b) / (h + inv_b), -MAX_STEP, MAX_STEP)
        b = np.clip(b + step, -B_LIMIT, B_LIMIT)
        biggest = max(biggest, np.abs(step).max(initial=0.0))
        lam += max(-MAX_STEP, min(MAX_STEP, (g_l - (lam - LAMBDA0) * inv_l) / (h_l + inv_l)))
        # Moving every skill and every difficulty by the same amount changes no prediction, only the
        # priors, so the steps above crawl along that line: take the best such move in one go.
        if n_players or n_levels:
            shift = -(theta.sum() * inv_t + (b - b0).sum() * inv_b) / (n_players * inv_t + n_levels * inv_b)
            theta = theta + shift
            b = np.clip(b + shift, -B_LIMIT, B_LIMIT)
            biggest = max(biggest, abs(shift))
        if biggest < 1e-4:
            break
    return theta.tolist(), b.tolist(), float(lam)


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
        theirs.sort(key=lambda row: (_when(row), int(row.get("before") or 0)))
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


RUNS = [run for run in itertools.takewhile(lambda run: run[0] <= MAX_TRY, _steps(2 * MAX_TRY))]
RUN_STARTS = [a for a, _ in RUNS]
RUN_LOGS = array("d", (math.log((a + z) / 2.0) for a, z in RUNS))
RUN_TRIES = array("i", (z - a + 1 for a, z in RUNS))


class Data:
    """The fit's inputs, and the counts shown with the result."""

    def __init__(self):
        self.players, self.levels = {}, {}              # who and which -> the index in the fit
        self.lk, self.n, self.y = array("d"), array("i"), array("b")
        self.whose = array("i"), array("i"), array("i")         # player, level and how many rows, one for each pair
        self.level_players, self.level_tries, self.player_tries, self.player_levels = {}, {}, {}, {}
        self.seeds = {}

    def add(self, rows):
        """All the visits of one or more players."""
        for row in rows:
            attempts = row.get("attempts")
            if attempts:
                # The counts with the share of finishers win over those without, then the newest (the highest).
                rank = (row.get("finish") is not None, attempts)
                if rank > self.seeds.get(row["code"], ((False, 0), None))[0]:
                    self.seeds[row["code"]] = (rank, (attempts, row.get("successes") or 0, row.get("finish"), row.get("tried") or 0, row.get("plays") or 0))
        for (gsid, code), visits in first_clears(rows).items():
            p = self.players.setdefault(gsid, len(self.players))
            l = self.levels.setdefault(code, len(self.levels))
            before = len(self.lk)
            for first, last, cleared in visits:
                self._run(first, last - cleared)
                if cleared:
                    self._row(last, last, 1)
            for kept, value in zip(self.whose, (p, l, len(self.lk) - before)):
                kept.append(value)
            n = sum(last - first + 1 for first, last, _ in visits)
            for counts, key, more in ((self.level_players, code, 1), (self.level_tries, code, n), (self.player_tries, gsid, n), (self.player_levels, gsid, 1)):
                counts[key] = counts.get(key, 0) + more

    def _row(self, a, z, cleared):
        self.lk.append(math.log((a + z) / 2.0))
        self.n.append(z - a + 1)
        self.y.append(cleared)

    def _run(self, first, last):
        """The failed tries `first` to `last` of a visit, in the runs of _steps."""
        if last < first:
            return
        i, j = bisect.bisect_right(RUN_STARTS, first) - 1, bisect.bisect_right(RUN_STARTS, last) - 1
        self._row(first, min(RUNS[i][1], last), 0)
        if j > i:
            self.lk.extend(RUN_LOGS[i + 1:j])
            self.n.extend(RUN_TRIES[i + 1:j])
            self.y.extend(bytes(j - i - 1))
            self._row(RUNS[j][0], min(RUNS[j][1], last), 0)

    def fitted(self):
        """(theta, b, lambda) of the best fit."""
        # A level the counts say nothing about starts as an average one (at 0 it would start as one of about 2 tries).
        seeded = [start_b(self.seeds[code][1], LAMBDA0) if code in self.seeds else None for code in self.levels]
        known = [b for b in seeded if b is not None]
        average = sum(known) / len(known) if known else 0.0
        p, l, rows = (np.frombuffer(a, dtype=np.intc) if len(a) else np.zeros(0, dtype=np.intc) for a in self.whose)
        as_array = lambda a, kind: np.frombuffer(a, dtype=kind) if len(a) else np.zeros(0, dtype=kind)
        return fit(np.repeat(p, rows), np.repeat(l, rows), as_array(self.lk, np.double), as_array(self.n, np.intc), as_array(self.y, np.int8),
                   len(self.players), len(self.levels), [average if b is None else b for b in seeded])


VISIT_FIELDS = {"_id": 0, "gsid": 1, "code": 1, "players": 1, "before": 1, "tries": 1, "clears": 1, "at": 1, "received_at": 1,
                "attempts": 1, "successes": 1, "finish": 1, "tried": 1, "plays": 1}


def _by_player(tries):
    """The stored visits, one player's at a time (the index on gsid has them in that order)."""
    rows, whose = [], None
    for row in tries.find({}, VISIT_FIELDS).sort("gsid", 1).batch_size(2000):
        if row["gsid"] != whose:
            if rows:
                yield rows
            rows, whose = [], row["gsid"]
        rows.append(row)
    if rows:
        yield rows


def _replace(results, key, docs):
    """Writes the new results, then removes whatever this fit didn't produce."""
    for at in range(0, len(docs), 1000):
        results.bulk_write([ReplaceOne({k: doc[k] for k in key}, doc, upsert=True) for doc in docs[at:at + 1000]], ordered=False)


def _run_fit(db) -> dict:
    started = time.monotonic()
    data = Data()
    for rows in _by_player(db.tries):
        data.add(rows)
    theta, b, lam = data.fitted()
    now = datetime.now(timezone.utc)
    level_docs = []
    for code, l in data.levels.items():
        expected = expected_tries(0.0, b[l], lam)
        level_docs.append({
            "code": code, "players": 1, "b": b[l], "expected": expected, "tier": tier(expected),
            "rated": data.level_players[code] >= MIN_PLAYERS_RATED, "n_players": data.level_players[code],
            "n_tries": data.level_tries[code], "fitted_at": now,
        })
    player_docs = []
    for gsid, p in data.players.items():
        n_tries, n_levels = data.player_tries[gsid], data.player_levels[gsid]
        player_docs.append({
            "gsid": gsid, "theta": theta[p], "n_tries": n_tries, "n_levels": n_levels,
            "established": n_tries >= ESTABLISHED_TRIES and n_levels >= ESTABLISHED_LEVELS,
            "fitted_at": now,
        })
    _replace(db.level_difficulty, ("code", "players"), level_docs)
    _replace(db.player_skill, ("gsid",), player_docs)
    db.level_difficulty.delete_many({"players": 1, "fitted_at": {"$lt": now}})
    db.player_skill.delete_many({"fitted_at": {"$lt": now}})
    summary = {
        "lambda": lam, "observations": sum(data.n), "levels": len(level_docs),
        "rated": sum(1 for d in level_docs if d["rated"]), "players": len(player_docs),
        "seconds": round(time.monotonic() - started, 2), "fitted_at": now, "rules": RULES,
    }
    db.difficulty_meta.replace_one({"_id": "fit"}, {"_id": "fit", **summary}, upsert=True)
    return summary


async def run_fit() -> dict:
    """Reads every visit, fits, and replaces the stored results. Returns a summary. All of it in a thread, with the
    plain driver under motor's: the requests go on meanwhile."""
    global _ratings
    summary = await asyncio.to_thread(_run_fit, db.delegate)
    _ratings = None
    _skills.clear()
    logger.info("difficulty fit: %s", {k: v for k, v in summary.items() if k != "fitted_at"})
    return summary


# --------------------------------------------------------------------------- #
# The last fit's results, in memory: only a fit changes them, and only this process runs one.
# --------------------------------------------------------------------------- #

RATINGS_SECONDS = 6 * 3600


class Ratings:
    def __init__(self):
        self.levels = {}        # code -> (b, rated)
        self.rated = []         # (b, code) of the rated ones, easiest first
        self.lam = LAMBDA0
        self.at = time.monotonic()


_ratings = None
_reading = asyncio.Lock()
_skills = Memo(3600, 20_000)       # gsid -> theta


async def ratings() -> Ratings:
    global _ratings
    async with _reading:
        if _ratings is None or time.monotonic() - _ratings.at > RATINGS_SECONDS:
            new = Ratings()
            meta = await db.difficulty_meta.find_one({"_id": "fit"})
            if meta and "lambda" in meta:
                new.lam = float(meta["lambda"])
            async for d in db.level_difficulty.find({"players": 1}, {"_id": 0, "code": 1, "b": 1, "rated": 1}).batch_size(2000):
                new.levels[d["code"]] = (float(d["b"]), bool(d.get("rated")))
            new.rated = sorted((b, code) for code, (b, rated) in new.levels.items() if rated)
            _ratings = new
        return _ratings


async def skill(gsid) -> float:
    """The player's theta; 0, the average, until they are established. Never shown to anybody."""
    if not gsid:
        return 0.0
    theta = _skills.get(gsid)
    if theta is None:
        mark = _skills.mark
        found = await db.player_skill.find_one({"gsid": gsid}, {"theta": 1, "established": 1})
        theta = float(found["theta"]) if found and found.get("established") else 0.0
        _skills.put(gsid, theta, mark)
    return theta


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
