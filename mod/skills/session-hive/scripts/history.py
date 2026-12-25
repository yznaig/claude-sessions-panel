#!/usr/bin/env python3
"""history.py: keep closed sessions that another session or a timer started out of the user's own session history.

Claude Code's VS Code panel lists every transcript in ~/.claude/projects and has no setting for who started one. So a
closed session the user neither started nor typed in is moved, transcript and `<id>/` folder together, to
~/.claude-moved/projects/<same folder>/: every reader of ~/.claude*/projects still finds it, and VS Code doesn't.

  history.py plan [--rows]        what would move and what stays, by kind and by reason; changes nothing
  history.py move [ID ...] [--limit N]   move what qualifies (only these ids; at most N)
  history.py nightly              finish anything cut off, move what qualifies, check it: exit 1 with FAILED lines on a fault
  history.py back ID ... | --all  put sessions back where they were
  history.py where ID             where a session's transcript is now

Moves: errands, sub-sessions, a kit lead's or builder's successors, sessions a timer started (origin.py says which).
Never: the user's own, sit-downs, Desks, a successor on a thread of the user's, a script run, an unknown starter, any
session the user typed in; nor one that is live, asleep, on a panel's list, holding a waiting message, written in the
last QUIET_S, or that a live or asleep session came from (its parent, predecessor, or the session it was resumed from).

Every move is written to ~/.claude-moved/manifest.ndjson before and after it, so a cut-off one is finished by the next
run. The paths other records keep follow it: the job's `linkScanPath`, children.json's `transcript`, the panel's links.
Nothing is deleted. The session itself resumes only from ~/.claude/projects: `back` runs first (the panel and hive.py's
wake do it themselves)."""
import argparse
import collections
import contextlib
import glob
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import origin  # noqa: E402

HOME = os.path.expanduser('~')
PROJECTS = os.path.join(HOME, '.claude', 'projects')
MOVED = os.path.join(HOME, '.claude-moved', 'projects')
MANIFEST = os.path.join(HOME, '.claude-moved', 'manifest.ndjson')
README = """# Sessions moved out of the user's history
> Closed Claude Code sessions another session or a timer started, kept whole; `manifest.ndjson` has a line per move.
> Written by claude-sessions-panel's history.py. Put one back with `history.py back <id>`, all with `back --all`.
"""
QUIET_S = 3600                 # written this recently: left for the next run
PANEL_FRESH_S = 7 * 86400      # a panel window that last wrote before this is closed for good: its list counts for nothing
SID = re.compile(r'[0-9A-Za-z-]{8,64}')


class Fault(Exception):
    pass


@contextlib.contextmanager
def locked():
    import fcntl
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    with open(MANIFEST + '.lock', 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def note(rec):
    readme = os.path.join(os.path.dirname(MANIFEST), 'README.md')
    if not os.path.exists(readme):
        with open(readme, 'w') as f:
            f.write(README)
    with open(MANIFEST, 'a') as f:
        f.write(json.dumps({'at': time.time(), **rec}) + '\n')
        f.flush()
        os.fsync(f.fileno())


def manifest():
    """{session id: its newest line}."""
    out = {}
    try:
        with open(MANIFEST) as f:
            for line in f:
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    r = json.loads(line)
                    out[r['id']] = r
    except OSError:
        pass
    return out


# ---------- what may move ----------

def movable_kind(r):
    """Whether who started it, and the user never typing in it, let a session move."""
    if not r or origin.mine(r) or r['typed']:
        return False
    return r['who'] in ('errand', 'sub-session', 'timer') or (r['who'] == 'successor' and r.get('root') in ('errand', 'sub-session'))


def kept_ids(found):
    """{session id or its first 8: why it stays} for every session in use, or that one in use came from."""
    h = origin.hive()
    out = {}
    reg = h.registry()
    using = {r['sessionId']: 'live' for r in reg.values() if r.get('sessionId')}
    using.update((r['jobId'], 'live') for r in reg.values() if isinstance(r.get('jobId'), str) and r['jobId'])
    for _, _, st in h.asleep_sessions(reg, None):
        using.setdefault(st['sessionId'], 'asleep')
    for row in h.panel_rows():
        if isinstance(row.get('id'), str) and time.time() - (row.get('savedAt') or 0) / 1000 < PANEL_FRESH_S:
            using.setdefault(row['id'], 'on a panel list')
    out.update(using)
    by = collections.defaultdict(list)
    for k in h.children():
        for i in (k.get('bgId'), k.get('sessionId')):
            if i:
                by[i[:8]].append(k)
    for sid in using:
        for k in by.get(sid[:8], ()):
            for i in (k.get('parentId'), k.get('successorOfId'), *(k.get('wokeFrom') or [])):
                if i:
                    out.setdefault(i, 'a session in use came from it')
        todo, seen = [sid], set()
        while todo:
            f = found.get(todo.pop()) or {}
            for i in f.get('forks') or []:
                if i not in seen:
                    seen.add(i)
                    todo.append(i)
                    out.setdefault(i, 'a session in use came from it')
    for folder in (h.HELD, h.INBOX):
        for p in glob.glob(os.path.join(folder, '*.ndjson')):
            out.setdefault(os.path.basename(p)[:-7], 'a message waits for it')
    return out


def plan(only=None):
    """[(session id, path, record, why it stays or None)] for every session in ~/.claude/projects."""
    found = origin.scans()
    who, keep = origin.look(found), kept_ids(found)
    now, out = time.time(), []
    for sid, f in found.items():
        path = f['path']
        if not path.startswith(PROJECTS + os.sep) or (only and not any(sid.startswith(i) for i in only)):
            continue
        r = who.get(sid)
        why = None
        if not movable_kind(r):
            why = 'typed in' if r and r['typed'] and not (r['who'] in ('user', 'sit-down', 'desk')) else 'kind'
        else:
            why = keep.get(sid) or keep.get(sid[:8])
            if not why:
                with contextlib.suppress(OSError):
                    if now - f['seen'][1] / 1e9 < QUIET_S:
                        why = 'written in the last hour'
        out.append((sid, path, r, why))
    return out


def in_use(sid):
    """Asked again right before a move: a session can wake while others are being moved."""
    return any(r.get('sessionId') == sid or r.get('jobId') == sid[:8] for r in origin.hive().registry().values())


# ---------- the records that name a transcript ----------

def follow_job(sid, old, new):
    """Point the job record's linkScanPath at the transcript's new place; its times stay (readers go by them)."""
    for p in glob.glob(os.path.join(HOME, '.claude*', 'jobs', sid[:8], 'state.json')):
        try:
            st = os.stat(p)
            with open(p) as f:
                body = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(body, dict) and body.get('linkScanPath') == old:
            body['linkScanPath'] = new
            tmp = f'{p}.{os.getpid()}.tmp'
            with open(tmp, 'w') as f:
                json.dump(body, f, indent=2)
            os.chmod(tmp, st.st_mode & 0o777)
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, p)


def follow_children(paths):
    """children.json's `transcript` fields: {old: new}."""
    import fcntl
    h = origin.hive()
    with open(h.CHILDREN + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        kids, hit = h.children(), False
        for k in kids:
            if k.get('transcript') in paths:
                k['transcript'], hit = paths[k['transcript']], True
        if hit:
            h.save_children(kids)


def links_to(path):
    """The panel's links to a transcript (move.js `place`), in any folder of ~/.claude/projects."""
    return [p for p in glob.glob(os.path.join(PROJECTS, '*', os.path.basename(path))) if os.path.islink(p)]


# ---------- moving ----------

def shift(src, dst):
    """Rename a transcript and its folder. Either half may be done already (a run cut off); never over a file there."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    for a, b in ((src[:-6], dst[:-6]), (src, dst)):       # the folder first: the transcript is what readers look for
        if os.path.lexists(a):
            if os.path.lexists(b):
                raise Fault(f'{b} is there already')
            os.rename(a, b)
    if not os.path.isfile(dst):
        raise Fault(f'{src} is gone')


def carry_out(rec):
    """Do a `moving` line's move (or what is left of it), and write its `moved` line."""
    for p in rec['links']:
        if os.path.islink(p):
            os.unlink(p)                                  # made again by `back`
    shift(rec['from'], rec['to'])
    follow_job(rec['id'], rec['from'], rec['to'])
    note({**{k: v for k, v in rec.items() if k != 'at'}, 'op': 'moved'})


def undo(rec):
    shift(rec['to'], rec['from'])
    follow_job(rec['id'], rec['to'], rec['from'])
    for p in rec['links']:
        if not os.path.lexists(p):
            with contextlib.suppress(OSError):
                os.symlink(rec['from'], p)
    note({**{k: v for k, v in rec.items() if k != 'at'}, 'op': 'back'})


def recover():
    """Finish the moves a stopped run left half done: [fault lines]."""
    faults, paths = [], {}
    for rec in manifest().values():
        try:
            if rec['op'] == 'moving':
                carry_out(rec)
                paths[rec['from']] = rec['to']
            elif rec['op'] == 'returning':
                undo(rec)
                paths[rec['to']] = rec['from']
        except (OSError, Fault) as e:
            faults.append(f"{rec['id'][:8]} ({rec.get('name')}): {e}")
    if paths:
        follow_children(paths)
    return faults


def move(only=None, limit=None):
    """(how many moved by kind, fault lines)."""
    done, faults, paths = collections.Counter(), [], {}
    try:
        for sid, path, r, why in plan(only):
            if why or (limit is not None and sum(done.values()) >= limit) or in_use(sid):
                continue
            rec = {'op': 'moving', 'id': sid, 'name': r['name'], 'who': r['who'], 'by': r['parent'], 'from': path,
                   'to': os.path.join(MOVED, os.path.relpath(path, PROJECTS)), 'links': links_to(path)}
            if os.path.lexists(rec['to']) or os.path.lexists(rec['to'][:-6]):
                faults.append(f"{sid[:8]} ({r['name']}): {rec['to']} is there already")
                continue
            note(rec)
            try:
                carry_out(rec)
            except (OSError, Fault) as e:
                faults.append(f"{sid[:8]} ({r['name']}): {e}")
                continue
            paths[path] = rec['to']
            done[r['who']] += 1
    finally:
        if paths:
            follow_children(paths)
    return done, faults


def back(ids=None):
    """Put sessions back (None: every one): ([ids back], [fault lines])."""
    done, faults, paths = [], [], {}
    lines = manifest()
    want = [r for r in lines.values() if r['op'] in ('moved', 'moving', 'returning') and (ids is None or any(r['id'].startswith(i) for i in ids))]
    for i in ids or ():
        if not SID.fullmatch(i) or not any(r['id'].startswith(i) for r in lines.values()):
            faults.append(f'{i}: never moved')
    for rec in want:
        try:
            note({**{k: v for k, v in rec.items() if k != 'at'}, 'op': 'returning'})
            undo(rec)
            paths[rec['to']] = rec['from']
            done.append(rec['id'])
        except (OSError, Fault) as e:
            faults.append(f"{rec['id'][:8]} ({rec.get('name')}): {e}")
    if paths:
        follow_children(paths)
    return done, faults


def bring_back(session_id):
    """For a reader about to resume a session: True when its transcript is in ~/.claude/projects or was never moved;
    raises Fault, saying why, when it was moved and can't be put back."""
    rec = manifest().get(session_id)
    if not rec or rec['op'] == 'back':
        return True
    with locked():
        rec = manifest().get(session_id)
        if rec['op'] != 'back':
            _, faults = back([session_id])
            if faults:
                raise Fault('; '.join(faults))
    return True


def check():
    """Fault lines for what the manifest says against what is on disk."""
    out = []
    for r in manifest().values():
        at = r['to'] if r['op'] == 'moved' else r['from']
        if not os.path.isfile(at):
            out.append(f"{r['id'][:8]} ({r.get('name')}): the manifest has it at {at}, and it isn't there")
        if r['op'] == 'moved' and os.path.lexists(r['from']):
            out.append(f"{r['id'][:8]} ({r.get('name')}): moved, and {r['from']} is there again")
    return out


def show_plan(rows, each):
    go, stay = collections.Counter(), collections.Counter()
    for sid, path, r, why in rows:
        kind = 'unknown' if not r else r['who'] + (f" on a thread of kind {r['root']}" if r.get('root') else '')
        if why is None:
            go[kind] += 1
        else:
            stay[(kind, why if why != 'kind' else 'its kind never moves')] += 1
        if each and why is None:
            print(f"{sid[:8]}  {kind:12} {r['name'] or '(no name)':32} started by {r['parent'] or '?'}  {path}")
    print(f'would move {sum(go.values())}: ' + ', '.join(f'{n} {k}' for k, n in go.most_common()))
    print(f'stay {sum(stay.values())}:')
    for (kind, why), n in sorted(stay.items(), key=lambda x: (x[0][0], -x[1])):
        print(f'  {n:5} {kind}: {why}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--rows', action='store_true')
    p = sub.add_parser('move')
    p.add_argument('ids', nargs='*')
    p.add_argument('--limit', type=int)
    sub.add_parser('nightly')
    p = sub.add_parser('back')
    p.add_argument('ids', nargs='*')
    p.add_argument('--all', action='store_true')
    p = sub.add_parser('where')
    p.add_argument('id')
    a = ap.parse_args()
    if a.cmd == 'plan':
        show_plan(plan(), a.rows)
        return 0
    if a.cmd == 'where':
        hits = [f['path'] for s, f in origin.scans().items() if s.startswith(a.id)]
        print('\n'.join(hits) or 'no such session')
        return 0 if hits else 1
    if a.cmd == 'back' and not a.all and not a.ids:
        ap.error('back needs an id, or --all')
    with locked():
        if a.cmd == 'back':
            got, faults = back(None if a.all else a.ids)
            print(f'{len(got)} put back')
        else:
            faults = recover()
            done, more = move(a.ids or None if a.cmd == 'move' else None, getattr(a, 'limit', None))
            faults += more
            if a.cmd == 'nightly':
                faults = list(dict.fromkeys(faults + check()))
            print(time.strftime('%Y-%m-%d %H:%M ') + f'{sum(done.values())} moved'
                  + (': ' + ', '.join(f'{n} {k}' for k, n in done.most_common()) if done else ''))
    for line in faults:
        print('FAILED ' + line)
    return 1 if faults else 0


if __name__ == '__main__':
    sys.exit(main())
