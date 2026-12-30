"""Shows what the difficulty rules in this checkout would change on the live levels. It only reads.

    python -X utf8 tools/difficulty_preview.py

It asks for the database's connection string (typed or pasted, shown as you type, never saved), reads the stored tries,
fits them with api/difficulty.py as it is here, and lists every level whose tier differs from the one players see now.
"""
import collections
import pathlib
import sys
import types

from pymongo import MongoClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.modules["api.db"] = types.SimpleNamespace(db=None)      # the model only: no .env, no second connection
from api import difficulty as model                         # noqa: E402

SCALES = ((model.EASY_BELOW, model.HARD_ABOVE), (20.0, 100.0))


def tier(expected, scale):
    return "easy" if expected < scale[0] else "medium" if expected <= scale[1] else "hard"


def main():
    uri = input("Connection string: ").strip()
    db = MongoClient(uri, serverSelectionTimeoutMS=15000)["LVLNet2"]
    rows = list(db.tries.find({}, model.VISIT_FIELDS))
    now = {d["code"]: d for d in db.level_difficulty.find({"players": 1}, {"_id": 0})}
    data = model.build(rows)
    _, b, lam = model.fit(data["obs"], len(data["players"]), len(data["levels"]), data["b0"])
    names = {d["code"]: d.get("name") for d in db.levels.find({"code": {"$in": sorted(set(now) | set(data["levels"]))}}, {"code": 1, "name": 1})}
    new = {}
    for code, i in data["levels"].items():
        n = data["level_players"][code]
        new[code] = (model.expected_tries(0.0, b[i], lam), n >= model.MIN_PLAYERS_RATED, n)
    print("%d visits, %d levels now, %d with the new rules, rated: %d now, %d new" % (
        len(rows), len(now), len(new), sum(1 for d in now.values() if d.get("rated")), sum(1 for e in new.values() if e[1])))
    print("long visits (over 500 tries): %d" % sum(1 for r in rows if (r.get("tries") or 0) > 500))
    for scale in SCALES:
        count = collections.Counter(tier(e[0], scale) for e in new.values() if e[1])
        print("rated levels, Easy under %g tries, Hard over %g: easy %d, medium %d, hard %d" % (*scale, count["easy"], count["medium"], count["hard"]))
    print("\nRated levels (tier now -> new, tries a typical player needs now -> new, players):")
    codes = [c for c in set(now) | set(new) if (now.get(c) or {}).get("rated") or (c in new and new[c][1])]
    for code in sorted(codes, key=lambda c: new[c][0] if c in new else 1e9):
        old, e = now.get(code), new.get(code)
        was = old["tier"] if old and old.get("rated") else "-"
        will = tier(e[0], SCALES[0]) if e and e[1] else "-"
        print("%s %-9s %-6s -> %-6s %7s -> %-7s %3s  %s" % (
            "*" if was != will else " ", code, was, will, "%.1f" % old["expected"] if old else "-", "%.1f" % e[0] if e else "-", e[2] if e else 0, names.get(code) or ""))


if __name__ == "__main__":
    main()
