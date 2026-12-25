#!/usr/bin/env python3
"""`hire_login.py <session name>`: the HIRE config folder a session started in ~/hire runs in (e1224-35), printed for
hive.py's `spawn` (WORKSPACE_LOGINS); or, when none can take it, nothing, and one line on stderr saying why.

Aaron's rule: the account whose week resets soonest, spread out between them. So, among the accounts with room, the
soonest weekly reset, and the less used of two that reset together (one at random when they are level: readings
are whole percents, and a burst of starts would all land on one). The accounts, their readings and when one is full
are the runner kit's (twoseat/crewlogin.py: 95% of the week, or a 5-hour window at 50%; the kit's defaults, not
Aaron's), so the folders and lines have one home. The kit's own crew is placed by the kit (crew_login.py), not here."""
import os
import random
import sys
import time
from typing import NamedTuple, Optional

KIT = os.path.expanduser('~/hire/docs/pass-off/runner/kit')
WAIT_S = 1.2            # how long the usage endpoints get to answer; hive.py stops this script at 5 s
TOGETHER_S = 10 * 60    # two weekly resets this close are one: the endpoint's times differ by fractions of a second


class Account(NamedTuple):
    name: str
    folder: str
    used: Optional[float]       # of its week, 0 to 1; None: never read
    resets: Optional[float]     # when its week resets; None: not known, or that reset has passed
    full: str                   # why no session may start there, '' when one may
    fresh: bool                 # read within the kit's half hour


def pick(accounts):
    """(the account to start on, None), or (None, why not). One read just now goes before one with only an old
    reading, whose room is a guess; one never read is not picked; an unknown reset ranks last."""
    if not accounts:
        return None, 'no HIRE account folder is signed in'
    free = [a for a in accounts if not a.full and a.used is not None]
    if not free:
        return None, 'no HIRE account can take it: ' + ', '.join(
            f'{a.name} {a.full or "could not be read"}' for a in sorted(accounts, key=lambda a: a.name))
    free = [a for a in free if a.fresh] or free
    when = lambda a: float('inf') if a.resets is None else a.resets
    soonest = min(map(when, free))
    together = [a for a in free if when(a) <= soonest + TOGETHER_S]
    least = min(a.used for a in together)
    return random.choice([a for a in together if a.used == least]), None


def accounts(now=None):
    """Every signed-in HIRE account, by the kit's own reading of them (old readings are read again first)."""
    if KIT not in sys.path:
        sys.path.insert(0, KIT)
    from pathlib import Path
    from twoseat import config, crewlogin, pool
    now = time.time() if now is None else now
    cfg = config.load_config(Path(KIT) / 'runner.json')
    seats = crewlogin.seats(cfg, now, time.monotonic() + WAIT_S)
    store = pool.Pool(cfg, Path(cfg.state_dir) / 'usage.json', clock=lambda: now)   # what seats just read, for the resets

    def resets(lane):
        at = store.usage(lane, now).windows.get(pool.WEEKLY, (None, None))[1]
        return at if at is not None and at > now else None
    return [Account(s.lane.name, str(s.folder), s.used, resets(s.lane), s.full, s.fresh) for s in seats]


def main():
    try:
        got, why = pick(accounts())
    except Exception as e:      # noqa: BLE001 (whatever broke, the session still starts, on the default login)
        got, why = None, f'the HIRE accounts could not be read ({type(e).__name__}: {e})'
    print(got.folder if got else why, file=sys.stdout if got else sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
