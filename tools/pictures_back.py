"""Puts every level's picture back into its level: only for going back to code from before api/pictures.py.

    python -X utf8 tools/pictures_back.py

Run it right after the older code is live: until then the newer code would keep new pictures apart again. It asks for
the database's connection string (typed or pasted, shown as you type, never saved). If it stops half way, run it again.
"""
import asyncio
import pathlib
import sys

from motor.motor_asyncio import AsyncIOMotorClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from api import pictures                         # noqa: E402


async def main():
    db = AsyncIOMotorClient(input("Connection string: ").strip(), serverSelectionTimeoutMS=15000)["LVLNet2"]
    print("%d pictures stored apart" % await db[pictures.PICTURES].count_documents({}))
    print("%d put back into their levels" % await pictures.put_back(db))


asyncio.run(main())
