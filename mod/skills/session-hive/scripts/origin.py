#!/usr/bin/env python3
"""origin.py: who started a Claude Code session, and whether the user typed in it. The one place that decides.

  origin.py who ID|TRANSCRIPT ...   one line each (--json: the records)
  origin.py refresh                 bring the kept answers up to date (origins.json), print a count by kind
  as a module: look() -> {session id: record}; of(id); mine(record); starter(record)

A record: `who` is one of WHO, `typed` how many turns the user typed in it (what a session, the hive or a timer
submitted is not theirs; a started session's opening is never theirs), `crew` True for a crew name (a kit lead, a
builder), `name`, `parent` the session that started it, `root` for a successor, the kind of the thread it carries on, `unsure` True when
the transcript can't show who typed its turns (written before Claude Code stamped them, or a summary whose original is gone).

Read from, in this order: a Desk's role in the hive log or its name; the hive's record of the spawn (children.json, by
id, by every id a wake gave it); the session it was resumed from (`derived-from`, via fork), answered the same way; its
opening words; how it was started (`entrypoint`, `derived-from` via launch). None of these: `unknown`, which no reader
may take for either side.

A transcript is scanned once, then only what was added (origins-scan.json); the answers are worked out again each time,
since a spawn record can come later than the transcript. Both files are caches: deleted, they are rebuilt."""
import argparse
import collections
import concurrent.futures
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
for p in (os.path.join(HERE, '..', '..', 'read-sessions', 'scripts'), HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

WHO = ('user', 'sit-down', 'desk', 'successor', 'errand', 'sub-session', 'timer', 'script', 'unknown')
LABEL = {'user': 'yours', 'sit-down': 'sit-down', 'desk': 'Desk', 'successor': 'successor', 'errand': 'errand',
         'sub-session': 'sub-session', 'timer': 'started by a timer', 'script': 'script run', 'unknown': 'starter unknown'}
FORMAT = 2                     # bump when scan() keeps something else
HEADLESS = ('sdk-cli', 'sdk-ts', 'sdk-py', 'sdk')
HUMAN = b'"kind":"human"'      # the engine's stamp on a prompt submitted as the user's (a wake and a brief carry it too)
DESK_NAME = re.compile(r'(?:^|-)desk(?:-\d+[a-z]?)?$', re.I)
STARTED = r'You are \*\*(?P<name>[^*\n]+)\*\*, '
OPENINGS = (
    ('sit-down', re.compile(STARTED + r'a sit-down\b')),
    ('successor', re.compile(STARTED + r'the successor that\b')),
    ('errand', re.compile(STARTED + r'an errand (?:sub-)?session\b')),
    ('timer', re.compile(STARTED + r'an? session the [^\n]{0,40}\btimer\b[^\n]{0,80}\bstarted\b')),
    ('sub-session', re.compile(STARTED + r'an? [^\n]{0,40}?sub-session\b')),
)
# Submitted as if typed, by something else than the hive (hive.hive_prompt knows its own).
MACHINE = ('[claude sessions panel]', '[restart]', '[From ', '[recovery note from', '[Request interrupted by user', '[Cross-session ',
           'Another Claude session sent a message:', 'This session is being continued from a previous conversation',
           'Base directory for this skill:', '<local-command', '<system-reminder>', '<artifact-content-authored-by-others',
           'Caveat: The messages below')
PLUGIN = re.compile(r'The [\w.-]+ plugin sent a message:')
EDITOR = re.compile(r'<(system-reminder|ide_selection|ide_opened_file)>.*?</\1>', re.S)


def hive():
    import hive as h
    return h


def home():
    return os.path.expanduser('~')


def kept(name):
    return os.path.join(home(), '.claude', 'session-hive', name)


def text_of(content):
    """A prompt's words with the editor's tags off, or '' for a tool result."""
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in content):
            return ''
        content = '\n'.join(b.get('text') or '' for b in content if isinstance(b, dict) and b.get('type') == 'text')
    return EDITOR.sub('', content).strip() if isinstance(content, str) else ''


def prompt_of(r):
    """The words of a prompt row, whoever submitted it: a user turn, or one queued while a turn ran; '' for others."""
    if not isinstance(r, dict) or r.get('isMeta') or r.get('isSidechain'):
        return ''
    if r.get('type') == 'user':
        return text_of((r.get('message') or {}).get('content'))
    q = r.get('attachment') if r.get('type') == 'attachment' else None
    if isinstance(q, dict) and q.get('type') == 'queued_command' and not q.get('isMeta'):
        return text_of(q.get('prompt'))
    return ''


def is_human(r):
    q = r.get('attachment') if r.get('type') == 'attachment' else r
    return ((q if isinstance(q, dict) else {}).get('origin') or {}).get('kind') == 'human'


def has_picture(r):
    """A turn that is only a pasted picture: no words, and the user's."""
    c = (r.get('attachment') or {}).get('prompt') if r.get('type') == 'attachment' else (r.get('message') or {}).get('content')
    if r.get('isMeta'):
        return False
    return isinstance(c, list) and any(isinstance(b, dict) and b.get('type') == 'image' for b in c)


def users_words(text):
    """Whether a prompt submitted as the user's holds the user's words. A slash command counts: the user ran it."""
    return bool(text) and not text.startswith(MACHINE) and not PLUGIN.match(text) and not hive().hive_prompt(text) \
        and not any(rx.match(text) for _, rx in OPENINGS)


def scan(path, was=None):
    """What a transcript says about its start and its typed turns: read whole once, then on from `was`."""
    st = os.stat(path)
    f = dict(was) if was and was.get('size', 0) <= st.st_size and was.get('opening') else {
        'size': 0, 'entry': '', 'opening': '', 'launch': '', 'forks': [], 'sub': False, 'name': '', 'typed': 0, 'stamped': False}
    with open(path, 'rb') as fh:
        fh.seek(f['size'])
        data = fh.read()
    end = data.rfind(b'\n') + 1          # whole lines only: one still being written is read next time
    at = 0
    while not f['opening'] and at < end:
        nl = data.index(b'\n', at)
        line, at = data[at:nl], nl + 1
        if b'"derived-from"' in line or b'"user"' in line or b'queued_command' in line:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get('type') == 'derived-from':
                for s in r.get('sessions') or []:
                    if isinstance(s, dict) and isinstance(s.get('id'), str):
                        if s.get('via') == 'fork':
                            f['forks'].append(s['id'])
                        elif s.get('via') == 'launch':
                            f['launch'] = s['id']
                        elif s.get('via') == 'subprocess':
                            f['sub'] = True
                continue
            text = prompt_of(r)
            if text:
                f['opening'], f['entry'], f['stamped'] = text[:400], r.get('entrypoint') or '', bool(r.get('origin'))
                # A resumed copy can open on the user's own words; a session's first start opens on its brief.
                f['typed'] += bool(f['forks']) and is_human(r) and users_words(text)
    if f['entry'] not in HEADLESS:
        while (hit := data.find(HUMAN, at, end)) >= 0:
            start, stop = data.rfind(b'\n', 0, hit) + 1, data.index(b'\n', hit)
            at = stop + 1
            try:
                r = json.loads(data[start:stop])
            except ValueError:
                continue
            if isinstance(r, dict) and is_human(r) and (users_words(prompt_of(r)) or has_picture(r)):
                f['typed'] += 1
    cut = data.rfind(b'{"type":"custom-title"', 0, end)
    if cut >= 0:
        try:
            f['name'] = json.loads(data[cut:data.index(b'\n', cut)]).get('customTitle') or f['name']
        except ValueError:
            pass
    f['size'] += end
    f['seen'] = [st.st_size, st.st_mtime_ns]
    return f


def scan_or_none(job):
    try:
        return scan(*job)
    except (OSError, ValueError):
        return None


def transcripts(roots=None):
    """{session id: its transcript}: the largest when one id has several. A link is the panel's: its file is elsewhere."""
    out = {}
    if roots is None:
        import find_sessions
        roots = find_sessions.roots()      # the same ones the searches read, the Windows side among them
    for root in roots:
        try:
            for d in os.scandir(root) if os.path.isdir(root) else ():
                if not d.is_dir():
                    continue
                for e in os.scandir(d.path):
                    if e.name.endswith('.jsonl') and e.is_file(follow_symlinks=False):
                        st = e.stat()
                        sid = e.name[:-6]
                        if sid not in out or st.st_size > out[sid][1][0]:
                            out[sid] = (e.path, [st.st_size, st.st_mtime_ns])
        except OSError:
            if root.startswith(home() + os.sep):          # the Windows side refusing a read costs only its own sessions
                raise
    return out


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def store(path, body):
    tmp = f'{path}.{os.getpid()}.tmp'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, 'w') as f:
            json.dump(body, f, separators=(',', ':'))
        os.replace(tmp, path)
    except OSError:
        pass          # a cache


def scans():
    """{session id: scan + path} for every transcript, reading only what changed."""
    was = load(kept('origins-scan.json'))
    was = was.get('scans', {}) if was.get('format') == FORMAT else {}
    out, todo = {}, []
    for sid, (path, seen) in transcripts().items():
        old = was.get(sid)
        if old and old.get('seen') == seen:
            out[sid] = {**old, 'path': path}
        else:
            todo.append((sid, path, old if old and old.get('path') == path else None))
    if len(todo) > 40:
        with concurrent.futures.ProcessPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            got = list(pool.map(scan_or_none, [(p, o) for _, p, o in todo], chunksize=8))
    else:
        got = [scan_or_none((p, o)) for _, p, o in todo]
    for (sid, path, _), f in zip(todo, got):
        if f:
            out[sid] = {**f, 'path': path}
    if todo or len(out) != len(was):
        store(kept('origins-scan.json'), {'format': FORMAT, 'scans': out})
    return out


def records():
    """({short id: spawn record}, {session ids that held a desk role}) from the hive."""
    kids = {}
    for k in hive().children():
        for i in [k.get('bgId'), (k.get('sessionId') or '')[:8], *(k.get('wokeFrom') or [])]:
            if i:
                kids[i[:8]] = k
    desks = set()
    try:
        with open(kept('log.ndjson'), errors='replace') as f:
            for line in f:
                if '"dir": "role"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if (r.get('role') or '').lower() == 'desk' and isinstance(r.get('fromId'), str):
                        desks.add(r['fromId'])
    except OSError:
        pass
    return kids, desks


class Origins:
    def __init__(self, found, kids, desks):
        self.found, self.kids, self.desks, self.done, self.cut = found, kids, desks, {}, False

    def of(self, sid, walk=()):
        if sid in self.done:
            return self.done[sid]
        if sid in walk:
            self.cut = True                # a loop in the records: what is worked out inside it is not kept
            return None
        f, k = self.found.get(sid) or {}, self.kids.get(sid[:8]) or {}
        if not f and not k:
            return None
        was = [self.of(i, (*walk, sid)) for i in f.get('forks') or [] if i != sid]
        was = next((w for w in was if w and w['who'] != 'unknown'), None)
        opened = next(((w, rx.match(f['opening'])['name']) for w, rx in OPENINGS if rx.match(f.get('opening') or '')), None)
        name = k.get('name') or (opened[1] if opened else '') or f.get('name') or ''
        r = {'who': 'unknown', 'typed': f.get('typed', 0), 'name': name, 'parent': k.get('parent') or ''}
        if sid in self.desks or DESK_NAME.search(name) or (was and was['who'] == 'desk'):
            r['who'] = 'desk'
        elif k:
            r['who'] = 'sit-down' if k.get('kind') == 'sit-down' else 'successor' if k.get('successor') else \
                'errand' if k.get('kind') == 'errand' else 'sub-session'
        elif was:
            r['who'], r['parent'] = was['who'], was['parent']
            if was.get('root'):
                r['root'] = was['root']
        elif f.get('entry') in HEADLESS or f.get('sub'):
            r['who'] = 'script'
        elif opened and (f.get('entry') != 'claude-vscode' or f.get('launch')):   # else a brief the user pasted in a tab
            r['who'] = opened[0]
        elif f.get('entry') == 'claude-vscode' and not f.get('forks'):
            r['who'] = 'user'
        elif f.get('launch') and not f.get('forks'):
            r['who'] = 'sub-session'
        if r['who'] == 'successor' and not r.get('root'):
            before = k.get('successorOfId') and self.of(k['successorOfId'], (*walk, sid))
            r['root'] = (before.get('root') or before['who']) if before else 'unknown'
        if hive().crew_name(name):
            r['crew'] = True
        if was:
            r['typed'] = max(r['typed'], was['typed'])
        if not f.get('stamped') and not (was and not was.get('unsure')):
            r['unsure'] = True
        if not walk:
            self.cut = False
        if not self.cut:
            self.done[sid] = r
        return r


def mine(r):
    """The user's: started by them, a sit-down, a Desk, or any session they typed in."""
    return bool(r) and (r['who'] in ('user', 'sit-down', 'desk') or r['typed'] > 0)


def starter(r):
    """A few words on who started it, for a list row."""
    if not r:
        return LABEL['unknown']
    said = LABEL[r['who']]
    if r['who'] not in ('user', 'desk', 'script', 'timer', 'unknown') and r.get('parent'):
        said += f" of {r['parent']}"
    return said + (f", you typed {r['typed']}×" if r['typed'] and r['who'] not in ('user', 'sit-down', 'desk') else '')


def look(found=None):
    """{session id: record} for every transcript on this machine; kept in origins.json for the panel
    (origins.js), which runs `script` to bring it up to date."""
    found = scans() if found is None else found
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))   # a chain of hand-offs is one call deep per link
    o = Origins(found, *records())
    out = {sid: o.of(sid) for sid in found}
    body = {'format': FORMAT, 'script': os.path.realpath(__file__), 'sessions': {s: {**r, 'mine': mine(r), 'label': starter(r)} for s, r in out.items()}}
    if body != load(kept('origins.json')):
        store(kept('origins.json'), body)
    return out


def of(session_id):
    return look().get(session_id)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('who')
    p.add_argument('session', nargs='+')
    p.add_argument('--json', action='store_true')
    sub.add_parser('refresh')
    a = ap.parse_args()
    got = look()
    if a.cmd == 'refresh':
        n = collections.Counter(r['who'] for r in got.values())
        print(', '.join(f'{LABEL[w]} {n[w]}' for w in WHO if n[w]))
        return 0
    bad = 0
    for want in a.session:
        sid = os.path.basename(want)
        sid = sid[:-6] if sid.endswith('.jsonl') else sid
        hits = [s for s in got if s.startswith(sid)]
        bad += not hits
        for s in hits:
            print(json.dumps({'id': s, **got[s], 'mine': mine(got[s])}) if a.json else
                  f"{s[:8]}  {got[s]['name'] or '(no name)'}: {starter(got[s])}" + ('' if mine(got[s]) else ', never typed in'))
        if not hits:
            print(f'{want}: no such session')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
