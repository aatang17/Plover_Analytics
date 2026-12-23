"""One build at a time for tables many readers share.

A shared table (every US company's ratios, the latest closes) is built on
first use and kept until its database changes. Kept with a plain "is it there?
no: build it", ten readers arriving together after a start build it ten times
over, and each build slows the others. On 2026-12-23 that, with two page
builds allowed at a time, left the whole site waiting for three minutes after
a deploy. `building(key)` lets the first caller build while the rest wait for
that one result; the caller looks again once inside.

One builder may ask for another table (ratios need closes, closes need split
events). Those needs never run in a circle, so waiting here cannot lock up;
the same thread may enter the same key twice.
"""
import contextlib
import threading

_GUARD = threading.Lock()
_BUILDS = {}   # key -> [lock, callers holding or waiting for it]


@contextlib.contextmanager
def building(key):
    with _GUARD:
        entry = _BUILDS.setdefault(key, [threading.RLock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _GUARD:
            entry[1] -= 1
            if not entry[1]:
                _BUILDS.pop(key, None)
