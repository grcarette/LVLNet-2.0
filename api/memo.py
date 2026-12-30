"""Answers kept in memory for a while, so that asking again doesn't ask the database.

Only for what this process changes itself, and drops here when it does: LVLNet's API runs as one process. `seconds` is
how long something changed behind its back (by hand, or by a second process one day) can go unnoticed.

An answer that was asked for before a change and arrives after it must not be kept: take `mark` before asking, and
hand it to put().
"""
import time
from collections import OrderedDict


class Memo:
    def __init__(self, seconds: float, most: int):
        self.seconds, self.most = seconds, most
        self._all = OrderedDict()
        self.mark = 0        # one more with every drop

    def get(self, key):
        found = self._all.get(key)
        if found is None:
            return None
        if time.monotonic() >= found[0]:
            del self._all[key]
            return None
        return found[1]

    def put(self, key, value, mark=None):
        if mark is not None and mark != self.mark:
            return
        self._all[key] = (time.monotonic() + self.seconds, value)
        self._all.move_to_end(key)
        if len(self._all) > self.most:
            self._all.popitem(last=False)

    def drop(self, key):
        self.mark += 1
        self._all.pop(key, None)

    def drop_where(self, test):
        """Drops every entry whose value passes `test`."""
        self.mark += 1
        for key in [k for k, (_, value) in self._all.items() if test(value)]:
            del self._all[key]

    def clear(self):
        self.mark += 1
        self._all.clear()
