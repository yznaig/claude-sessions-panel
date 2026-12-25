"""What a chain of hand-offs still owes (e1213-41, e1213-43, e1213-72).

kit-lead-101 wrote down four jobs due when the runner resumes; seven later hand-offs said only that "the block stands",
and all four fell off. Reading promises out of what a session writes was tried first: six outside reads each found new
wordings that lost a job or took one off wrongly. So nothing is read out of prose. A session records each promise with
`hive.py promise "<one job>"`, which prints its id, and the ledger holds it until that id is closed:

  Done: p-3fa2c1 commit 1a2b3c4d5 [in ~/some/repo]
  Done: p-3fa2c1 file ~/notes/regrade.md
  Done: p-3fa2c1 checked [12-13 ]14:05 by CAT-5            (a ticket, #PR, D-record, web address or `command`)
  Dropped: p-3fa2c1 by e1213-34                            (a decision recorded as "drop: p-3fa2c1 …")

That is the whole grammar: one id to a line, one proof, no other word. And they count in one place: the top of the
hand-off, under its title and the `>` lines of its header. Nothing can stand before them there that quotes or hides them,
so the hive need not judge what is an example (two outside reads showed it can't). A line further down that is meant as a
done line for a promise of this chain, and one up there that doesn't hold, is a fault, and the hive refuses the hand-off
rather than guess. A proof holds when its commit or file is there and newer than the promise, is not one the promise cites
itself, and closed no other promise. The hive can't tell whether it shows the job was done, only that it is real and its own.

The ledger is a file of records, only ever added to, and one lock covers reading it, checking against it and writing:
  promised, kept, dropped     a promise made and closed
  passed                      someone more holds a promise: a successor, a parent, whoever took it on. It takes it from
                              nobody, so only `kept` and `dropped` end one
  handing, handed             a session is about to start a successor, under a token of its own; it started, with this id.
                              What the session records from then on is passed there too
So who answers for a promise stands in the ledger itself. Each line ends with a sum of its own words, so one that was cut
short or changed is counted and said, never half believed.
"""
import contextlib
import fcntl
import hashlib
import html
import json
import math
import os
import re
import secrets
import subprocess
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field

TEXT_CAP = 600        # characters of a promise's words, refused past it and never cut (my default): one job is a line
ID = r'p-[0-9a-f]{6}'
ANY_ID = re.compile(rf'(?<![\w-]){ID}(?![\w-])')
WHOLE_PATH = r'(?:`(?P<{0}q>(?:~/|/)[^`]+)`|(?P<{0}p>(?:~/|/)[^\s`]+))'

SHAPE = re.compile(rf'(?:[-*+] {{1,4}})?(?P<word>Done|Dropped): (?P<t>`?)(?P<id>{ID})(?P=t),? +(?P<proof>\S.*?)\.?[ \t]*')
COMMIT = re.compile(r'commit (?P<t>`?)(?P<hash>[0-9a-f]{7,40})(?P=t)(?: in ' + WHOLE_PATH.format('c') + ')?')
FILE = re.compile('file ' + WHOLE_PATH.format('f'))
CHECKED = re.compile(r'checked (?:(?P<day>[0-9]{2}-[0-9]{2}) )?(?P<at>[0-9]{2}:[0-9]{2}) by '
                     r'(?P<by>`[^`]*\w[^`]*`|[A-Z]{2,6}-[0-9]+|#[0-9]+|D[0-9]+|https?://[A-Za-z0-9]\S*)')
BY_DECISION = re.compile(r'by (?P<decision>e[0-9]{4}-[0-9]+)')
DROPS = re.compile(rf'\s*drop: *(?P<ids>{ID}(?:, *{ID})*)(?![\w-])')       # how a decision says it drops a promise
IDISH = re.compile(r'\bp-[0-9a-f]{5,8}\b', re.I)
# a line meant as a done line, in the shape or not: it opens with the word, then a colon or the id itself
MEANT = re.compile(r'^[\W\d_]{0,40}(?:done|dropped|kept|landed|closed|answered|settled)\b(?:\s*\([^()]*\))?'
                   r'[\W_]{0,10}?(?::|(?=\bp-[0-9a-f]{5,8}\b))', re.I)
SHAPES = ('`Done: <id> commit <hash>` (with ` in <whole path>` for another repo than this session\'s), `Done: <id> file '
          '<whole path>`, `Done: <id> checked HH:MM by <a ticket, #PR, D-record, web address or command in backticks>`, or '
          '`Dropped: <id> by <decision id>`, with nothing else on the line')
HELD_PROOF = re.compile(r'commit [0-9a-f]{40,64}(?: [0-9a-f]{16}){1,2}|file \d+:\d+ \d+|checked \d+ by \S.*')      # as the ledger keeps one
# a web address as it is typed, with nothing in it that Markdown reads as something else
WEB = re.compile(r"https?://(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)\.?(?::(?P<port>[0-9]*))?(?P<rest>(?:[/?#][\w.~:/?#\[\]@!$&'()*+,;=%-]*)?)", re.I | re.A)
YEAR_2100 = 4102444800

FENCE = re.compile(r'^(?:[\s>]|[-*+]\s|\d{1,3}[.)]\s)*(```+|~~~+)([^`]*)$')      # in a quote or a list item too


# ---------- the ledger ----------

@dataclass
class Promise:
    id: str
    text: str
    at: float
    by: str              # the session that recorded it
    holders: list = field(default_factory=list)      # [{'name', 'id', 'token', 'roles': [role records], 'at': since when}]: each answers for it
    where: str = ''      # the folder it was recorded in
    closed: dict = None      # the `kept` or `dropped` record that ended it


@dataclass
class Session:
    """Who asks: its name, its id, the roles it holds, the ids of the other live sessions, every id a session was woken
    under ([(the one before, the new one)]), and the token it was started with where its own record says."""
    name: str
    id: str
    roles: list = field(default_factory=list)
    others: set = field(default_factory=set)
    woken: list = field(default_factory=list)
    token: str = ''

    def ids(self, start=None, later=False):
        """Every id this session has had before the one it has (with `later`, since): itself first."""
        ids = [i for i in (start or [self.id]) if i]
        for i in ids:
            ids += [x for was, now in self.woken for x, y in [(now, was) if later else (was, now)] if same_id(y, i) and x not in ids]
        return ids

    def all_ids(self):
        return self.ids(self.ids(), later=True)


def same_id(a, b):
    """Whether two session ids are one: the same, or a job's eight characters and the id that starts with them."""
    a, b = a or '', b or ''
    return bool(a and b) and (a == b or (min(len(a), len(b)) >= 8 and (a.startswith(b) or b.startswith(a))))


def signed(r):
    """A record with the sum of its words, by which a line that was changed is known."""
    return {**r, 'sum': f'{zlib.crc32(json.dumps(r).encode()):08x}'}


def role_tuple(r):
    return (os.path.realpath(os.path.expanduser(r.get('workspace') or '')), (r.get('area') or '').lower(), (r.get('role') or '').lower())


class Ledger:
    """The ledger as read, under its lock (`opened`). Raises OSError when it is there and can't be read."""

    def __init__(self, path):
        self.path = path
        self._read()

    def _read(self):
        self.found, self.damaged, self.used, self.handed, self.handing, self.raw = {}, [], set(), [], {}, b''
        with contextlib.suppress(FileNotFoundError):
            with open(self.path, 'rb') as f:
                self.raw = f.read()
        later = []
        for n, raw in enumerate(self.raw.split(b'\n'), 1):
            if not raw.strip():
                continue
            try:
                r = json.loads(raw)
                told = r.pop('sum')
                _valid(r)
                if told != signed(r)['sum']:
                    raise ValueError('not as it was written')
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
                self.damaged.append(n)
                for proof in re.findall(r'"proof": "([^"\\]+)"', raw.decode('utf-8', 'replace')):
                    self.used |= spent(proof)      # what can still be read of it
                continue
            kind = r['dir']
            if kind == 'handed':
                self.handed.append(r)
            elif kind == 'handing':
                self.handing[r['token']] = r      # written first, so that a ledger nobody can write stops a hand-off
            elif kind != 'promised':
                later.append((n, r))
            elif r['id'] in self.found:
                self.damaged.append(n)
            else:
                self.found[r['id']] = Promise(r['id'], r['text'], r['at'], r.get('from') or '?', [_holder(r, 'from', 'fromId')], r.get('workspace') or '')
        for n, r in later:
            p = self.found.get(r['id'])
            if r['dir'] != 'passed':
                self.used |= spent(r['proof'])      # whatever became of the line that recorded its promise
            if not p:
                self.damaged.append(n)      # the line that recorded it is gone or damaged
            elif r['dir'] == 'passed':
                p.holders.append(_holder(r, 'to', 'toId'))
            else:
                p.closed = p.closed or r
        self.damaged.sort()

    def add(self, records):
        """Add records, on disk before it returns. A line cut short by a crash is ended first, so it takes no other with it."""
        if not records:
            return
        new = b''.join(json.dumps(signed(r)).encode() + b'\n' for r in records)
        with open(self.path, 'ab') as f:
            f.write(new if not self.raw or self.raw.endswith(b'\n') else b'\n' + new)
            f.flush()
            os.fsync(f.fileno())
        self._read()

    # who answers for what

    def mine(self, me):
        """(a session's names, its own and the one it was started under; its ids; the tokens it was started with)."""
        ids = me.ids()
        started = [r for r in self.handed if any(same_id(r['toId'], i) for i in ids) or (me.token and r.get('token') == me.token)]
        return {me.name, *(r['to'] for r in started)} - {None, '', '?'}, ids, {me.token, *(r.get('token') for r in started)} - {None, ''}

    def owed(self, me):
        """[Promise] still open that this session answers for: it was given it, under an id or the token it was started with,
        or a role it holds was. By its name alone only where the ledger doesn't say which session had that name, or that one
        isn't live: so a doubt lists one too many, never one too few."""
        names, ids, tokens = self.mine(me)
        roles, started = {role_tuple(r) for r in me.roles}, {r['token']: r['toId'] for r in self.handed if r.get('token')}

        def ours(h):
            sid = h['id'] or started.get(h['token'])
            return (any(same_id(sid, i) for i in ids) or h['token'] in tokens or roles & {role_tuple(r) for r in h['roles']}
                    or (h['name'] in names and not any(same_id(sid, o) for o in me.others)))
        return [p for p in self.found.values() if not p.closed and any(ours(h) for h in p.holders)]

    def handed_on(self, me):
        """Whether this very session handed its work on: by its ids, since another may have had its name."""
        return any(same_id(r['fromId'], i) for r in self.handed for i in me.ids())

    def after(self, me):
        """[(name, id)] of every session down the line from this one: whom it handed its work to, whom they did, and so on.
        Whatever id each had then: one that was woken may have handed on since. Here a name does where an id is not known
        to lead on: one told too many costs nothing."""
        out, names, ids = [], set(), me.all_ids()
        while True:
            new = [r for r in self.handed if (r['to'], r['toId']) not in out
                   and (any(same_id(x, i) for x in (r['fromId'], *r.get('was', ())) for i in ids) or r.get('from') in names)]
            if not new:
                return out
            out += dict.fromkeys((r['to'], r['toId']) for r in new)
            names |= {r['to'] for r in new}
            ids = me.ids([*ids, *(r['toId'] for r in new)], later=True)

    def passing(self, promises, to, to_id, stamp, roles=(), token=''):
        """The records that make someone hold these promises too; none for one whom the ledger already says holds it."""
        held = lambda h: not token and same_id(h['id'], to_id) if to_id or token else h['name'] == to and not h['id'] and not h['token']
        return [{'at': time.time(), 'dir': 'passed', 'id': p.id, **stamp, 'to': to, **({'toId': to_id} if to_id else {}),
                 **({'token': token} if token else {}), **({'roles': list(roles)} if roles else {})} for p in promises
                if not any(held(h) for h in p.holders)]

    def passing_down(self, me, promises, stamp):
        """The records that pass promises to every session down the line."""
        started = {r['token']: r['toId'] for r in self.handed if r.get('token')}
        new = []
        for to, to_id in self.after(me):
            new += self.passing([p for p in promises if not any(same_id(started.get(h['token']), to_id) for h in p.holders)], to, to_id, stamp)
        return new

    def started(self, giver, stamp, to, to_id, token):
        """The session `giver` started as `to`, under `token`, is `to_id`: written down, in one write with what passes to it
        everything recorded while it was starting. Returns the promises recorded meanwhile, so in no brief."""
        told = any(r.get('token') == token for r in self.handed)
        was = [i for i in giver.ids() if i != stamp.get('fromId')]      # its earlier ids: no wake is written where the user reopened it
        new = {'at': time.time(), 'dir': 'handed', **stamp, **({'was': was} if was else {}), 'to': to, 'toId': to_id, 'token': token}
        self.handed += [] if told else [new]      # as it will stand
        late = self.passing_down(giver, self.owed(giver), stamp)
        self.add([*late, *([] if told else [new])])      # last: cut short, the write leaves a line that is said
        since = (self.handing.get(token) or {}).get('at')
        return [p for p in self.found.values() if not p.closed and since and p.at >= since and not same_id(p.holders[0]['id'], to_id)
                and any(same_id(h['id'], to_id) for h in p.holders)]

    def settle(self, me):
        """A session whose start was cut short (it runs, and no line says who it is) says so itself, by the token it was
        started with: from then on it is the next of its chain like any other."""
        h = self.handing.get(me.token)
        if h and h.get('fromId') and me.id and not any(r.get('token') == me.token for r in self.handed):
            giver = Session(h.get('from') or '?', h['fromId'], others=me.others | {me.id},
                            woken=me.woken + [(was, h['fromId']) for was in h.get('was', [])])      # as it knew itself then
            self.started(giver, {k: h[k] for k in ('from', 'fromId', 'workspace') if k in h}, h['to'], me.id, me.token)

    def record(self, text, me, stamp, roles):
        """Put a promise in the ledger, held by every session down the line too, in one write; returns (it, their names). Its
        id is one no line has held, and a random one, so that a slip in copying it names no other promise."""
        pid = next(i for i in iter(lambda: 'p-' + secrets.token_hex(3), None) if i.encode() not in self.raw)
        new = {'at': time.time(), 'dir': 'promised', 'id': pid, **stamp, 'text': text, **({'roles': roles} if roles else {})}
        down = self.passing_down(me, [Promise(pid, text, new['at'], '')], stamp)
        self.add([*down, new])      # last: cut short, the write leaves a line that is said, not a promise some don't hold
        return self.found[pid], list(dict.fromkeys(r['to'] for r in down))

    def close(self, good, stamp, where):
        self.add([{'at': time.time(), 'dir': 'dropped' if word == 'Dropped' else 'kept', 'id': p.id, 'proof': what, **stamp, 'in': where}
                  for p, word, what in good])


def _valid(r):
    """Raises when a record lacks what its kind needs."""
    def words(*keys):      # (said by name, so a wrong kind of value is a damaged line)
        return all(isinstance(r.get(k), str) and r[k].strip() for k in keys)

    def text_or_none(d, keys):
        return all(isinstance(d.get(k), (str, type(None))) for k in keys)
    kind, at, roles = r['dir'], r['at'], r.get('roles') or []
    proof = r.get('proof')
    needs = {'promised': lambda: words('id', 'text') and (words('from') or words('fromId')),
             'passed': lambda: words('id') and (words('to') or words('toId')),
             'kept': lambda: words('id', 'proof') and HELD_PROOF.fullmatch(proof), 'dropped': lambda: words('id', 'proof') and re.fullmatch(
                 r'e\d{4}-\d+', proof), 'handing': lambda: words('to', 'token'), 'handed': lambda: words('to', 'toId', 'fromId')}
    if not (isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) and 0 < at < YEAR_2100
            and text_or_none(r, ('from', 'fromId', 'to', 'toId', 'token', 'workspace'))
            and isinstance(r.get('was', []), list) and all(isinstance(x, str) for x in r.get('was', []))
            and isinstance(roles, list) and all(isinstance(x, dict) and text_or_none(x, ('workspace', 'area', 'role')) for x in roles)
            and needs[kind]() and ('id' not in r or re.fullmatch(ID, r['id']))):
        raise ValueError(kind)


def _holder(r, name, sid):
    return {'name': r.get(name), 'id': r.get(sid), 'token': r.get('token'), 'roles': r.get('roles') or [], 'at': r['at']}


@contextlib.contextmanager
def opened(path, wait=True):
    """The ledger, for reading it and for adding to it what follows from what was read: nobody else adds meanwhile. Without
    `wait`, BlockingIOError when somebody has it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield Ledger(path)


# ---------- done lines ----------

def pasted(lines):
    """The line numbers of each paste between ``` or ~~~, its marks included; one never closed is no paste. As in
    Markdown, a paste ends at a mark as long as its first or longer, so one may hold another."""
    out, first = set(), None
    for n, ln in lines:
        m = FENCE.match(ln)
        if m and first is None:
            first = (m.group(1), n)
        elif m and m.group(1).startswith(first[0]) and not m.group(2).strip():
            out |= set(range(first[1], n + 1))
            first = None
    return out


def done_lines(text, open_ids):
    """([(line number, id, word, proof)], [(line number, what it names, why)]) of a hand-off: the done lines at its top, and
    the lines meant as one that can't count: there, in no shape the hive reads; or further down, for a promise in
    `open_ids`. Line numbers count what Markdown does: a line feed or a carriage return ends a line, nothing else."""
    lines = re.split(r'\r\n|\r|\n', text.removeprefix('\ufeff'))
    out, faults, at = [], [], 0

    def blank(ln):      # as Markdown has it: spaces and tabs. With any other character a quote or a list goes on through it
        return not ln.strip(' \t')
    while at < len(lines) and blank(lines[at]):
        at += 1
    at += at < len(lines) and lines[at].startswith('# ')
    while at < len(lines) and (blank(lines[at]) or lines[at].startswith('>')):
        at += 1
    first = at
    while at < len(lines) and (blank(lines[at]) or SHAPE.fullmatch(lines[at])):
        m = SHAPE.fullmatch(lines[at])
        if m:
            after, under = lines[at + 1] if at + 1 < len(lines) else '', next((x for x in lines[at + 1:] if not blank(x)), '')
            ids = IDISH.findall(lines[at])
            if len(ids) > 1:
                faults.append((at + 1, ', '.join(ids), f'it is in none of the shapes the hive reads: {SHAPES}'))
            elif at == first and at and not blank(lines[at - 1]):
                faults.append((at + 1, m['id'], 'it runs on from the line above: leave a blank line before it'))
            elif (not blank(after) and not SHAPE.fullmatch(after)) or under[:1].isspace():
                faults.append((at + 1, m['id'], 'what is under it runs on from it or belongs to it: leave a blank line after it, '
                                                'and nothing indented under it'))
            else:
                out.append((at + 1, m['id'], m['word'], m['proof']))
        at += 1
    for n, ln in enumerate(lines, 1):
        ids = IDISH.findall(ln)
        if first < n <= at or not ids or not MEANT.match(ln) or not (n == at + 1 or open_ids & {i.lower() for i in ids}):
            continue
        shape = SHAPE.fullmatch(ln) and len(ids) == 1
        if n == at + 1 and not shape:
            why = f'it is in none of the shapes the hive reads: {SHAPES}'
        else:
            why = ('done lines count only at the top of the hand-off, under its title and before anything else: move it there, or take it out '
                   'if it is an example' + ('' if shape else f'. It is to be in one of the shapes the hive reads: {SHAPES}'))
        faults.append((n, ', '.join(ids), why))
    return out, faults


def check(done, ledger, mine, cwd, never, decisions):
    """([(Promise, word, what the proof is)], [(line number, id, why)]) of done_lines' first answer: those that close a
    promise and those that don't. `mine`: the ids this session answers for; `cwd`: where a bare commit is looked up;
    `never`: files and folders that prove nothing (the hand-off itself); `decisions`: [(decision id, its words)]. A line for
    a promise already closed says nothing new."""
    good, faults, used, seen = [], [], set(ledger.used), set()
    for n, pid, word, proof in done:
        p, why = ledger.found.get(pid), None
        if not p:
            why = 'no promise has this id (`hive.py promises` lists yours)'
        elif pid in seen:
            why = 'two done lines name it: keep the one that is true'
        elif p.closed:
            continue
        elif pid not in mine:
            why = f'it is owed by {p.holders[-1]["name"]}, not by this chain (`hive.py promise --take {pid}` takes it on)'
        else:
            what, why = _proof(word, proof, p, cwd, never, decisions)
            if not why and word == 'Done' and spent(what) & used:
                why = ('that proof closed another promise: each needs its own (`checked HH:MM by …` what shows this one)'
                       '. A commit rebased, amended or reworded is the one it was')
            if not why:
                used |= spent(what)
                good.append((p, word, what))
        seen.add(pid)
        if why:
            faults.append((n, pid, why))
    return good, faults


def _proof(word, said, p, cwd, never, decisions):
    """(what the proof is, None) when it holds for this promise, else (None, why not)."""
    if word == 'Dropped':
        m = BY_DECISION.fullmatch(said)
        if not m:
            return None, 'a dropped promise names the decision that dropped it, and nothing else: `by e1213-34`'
        dropped = [DROPS.match(words) for i, words in decisions if i == m['decision']]
        if any(d and p.id in ANY_ID.findall(d['ids']) for d in dropped):
            return m['decision'], None
        return None, (f'{m["decision"]} is no recorded decision that opens with `drop: {p.id}`: on the user\'s word, record one '
                      f'(`decide … "drop: {p.id} <why>"`, with `--restates` where they said it under another)')
    for shape, holds in ((COMMIT, _commit), (FILE, _file), (CHECKED, _checked)):
        m = shape.fullmatch(said)
        if m:
            return holds(m, p, cwd, never)
    return None, f'"{said[:80]}" is no proof the hive reads: {SHAPES}'


def spent(proof):
    """What a held proof uses up. A commit: its hash, and two names that outlast it: who wrote it when, with its first line
    (kept by a rebase, a cherry-pick, an amend) and with its change (kept by a rewording)."""
    kind, _, rest = proof.partition(' ')
    return {f'commit {x}' for x in rest.split()} if kind == 'commit' else {proof}


def _git(where, *args, said=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        r = subprocess.run(['git', '--no-replace-objects', '-C', where, *args], capture_output=True, text=True, errors='surrogateescape',
                           timeout=20, env=env, **({'stdin': subprocess.DEVNULL} if said is None else {'input': said + '\n'}))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    return r.stdout.strip() if r.returncode == 0 else ''


def _commit(m, p, cwd, never):
    where = os.path.expanduser(m['cq'] or m['cp'] or cwd)
    sha = _git(where, 'rev-parse', '--verify', '--quiet', m['hash'] + '^{commit}')
    if not sha or not sha.startswith(m['hash']):      # a branch or a tag may have a name that looks like a hash
        return None, f'there is no commit {m["hash"]} in {where} (one in another repo: `commit {m["hash"]} in <whole path>`)'
    def written(x):      # (when, {the names that outlast its hash})
        at, _, who = _git(where, 'show', '-s', '--format=%at %ae', x).partition(' ')
        change = _git(where, 'patch-id', '--stable', said=_git(where, 'diff-tree', '--root', '-p', '--no-ext-diff', x)).split(' ')[0]
        names = [('first line', _git(where, 'show', '-s', '--format=%s', x))] + [('change', change)] * bool(change)
        return at, [hashlib.sha256(repr((at, who, *n)).encode('utf-8', 'surrogateescape')).hexdigest()[:16] for n in names]
    made, known = written(sha)
    if not made.isdigit() or int(made) <= p.at:      # git keeps whole seconds: one of the same second may be older
        return None, (f'commit {m["hash"]} is older than the promise ({when(p.at)}), so it can\'t have kept it (a rebase or an amend '
                      'keeps the time it was first written: show new work in an older commit with `checked HH:MM by …`)')
    cited = re.findall(r'[0-9a-fA-F]{4,64}', p.text)
    if any(sha.startswith(h.lower()) for h in cited) or any(
            x and set(written(x)[1]) & set(known) for x in (_git(where, 'rev-parse', '--verify', '--quiet', h + '^{commit}') for h in cited if len(h) >= 7)):
        return None, 'the promise cites that commit itself, so it proves nothing of it'
    return ' '.join(['commit', sha, *known]), None


def _file(m, p, cwd, never):
    said = os.path.expanduser(m['fq'] or m['fp'])
    if said.endswith('/') or not os.path.isfile(said):
        return None, f'there is no file {said}'
    path = os.path.realpath(said)
    st = os.stat(path)
    if any(path == x or path.startswith(x + os.sep) for x in map(os.path.realpath, never)) or (st.st_nlink > 1 and _linked(st, never)):
        return None, 'a hand-off, or a file the hive keeps, proves nothing'
    if st.st_mtime <= p.at:
        return None, f'{said} was last changed before the promise ({when(p.at)}), so it can\'t show it was kept'
    if _cites(p, path) or _cites(p, said):
        return None, 'the promise cites that file itself, so it proves nothing of it'
    return f'file {st.st_dev}:{st.st_ino} {st.st_mtime_ns}', None      # whatever name it goes by


def _linked(st, never):
    """Whether a file with more names than one has one of them among `never`, or in a folder there."""
    for x in never:
        for path in [x] if not os.path.isdir(x) else (os.path.join(d, f) for d, _, fs in os.walk(x) for f in fs):
            with contextlib.suppress(OSError):
                if os.path.samestat(os.stat(path), st):
                    return True
    return False


def _cites(p, path):
    """Whether a promise's words name this file: by its name, alone or with folders that fit, or by a path that leads to it
    (a link does), whole or from the folder it was recorded in. `old-notes.md` is not `notes.md`."""
    name, text = os.path.basename(path), p.text
    for m in re.finditer(rf'(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)', text):
        said = re.search(r'[^\s`"\'“”‘’()\[\]<>*:,;=|]*$', text[:m.start()]).group(0) + name
        if os.path.normpath(os.path.expanduser(said)) == path or path.endswith(re.sub(r'^(?:\.{1,2}/)+', '', said)):
            return True
    pairs = ('``', '""', "''", '“”', '‘’', '()', '<>')
    said = [x for a, b in pairs for x in re.findall(f'{re.escape(a)}([^{re.escape(a + b)}]+){re.escape(b)}', text)]
    for x in said + [w.strip('`"\'“”‘’()[]<>*,;:!?') for part in (text.split(), re.split(r'[\s=:,;|]+', text)) for w in part]:
        for whole in (x, x.rstrip('.')):
            with contextlib.suppress(OSError, ValueError):
                if whole and os.path.samefile(os.path.join(p.where or '/', os.path.expanduser(whole)), path):
                    return True
    return False


def _checked(m, p, cwd, never):
    now, year = time.time(), time.localtime().tm_year
    day = m['day'] or time.strftime('%m-%d')

    def stamp(y):
        """The moment a clock here showed that; the first one, when the clocks went back and it came twice."""
        t = time.strptime(f'{y}-{day} {m["at"]}', '%Y-%m-%d %H:%M')
        at = [time.mktime((*t[:8], dst)) for dst in (0, 1)]
        at = [x for x in at if time.strftime('%m-%d %H:%M', time.localtime(x)) == f'{day} {m["at"]}']
        if not at:
            raise ValueError('the clocks went past it')
        return min(at)
    found = []
    for y in (year, year - 1) if m['day'] else (year,):      # 12-31, written in January
        with contextlib.suppress(ValueError, OverflowError):
            found.append(stamp(y))
        if not found and day != '02-29':      # the clocks went past it, or no year has it
            break
    if not found:
        return None, f'{day} {m["at"]} is no time'
    at = next((x for x in found if p.at < x <= now), found[0])
    if at > now:
        return None, f'{day} {m["at"]} has not come yet (a check on another day: `checked 12-13 14:05 by …`)'
    if at <= p.at:
        return None, f'{day} {m["at"]} is before the promise was made ({when(p.at)}), or in the same minute'
    by, said = ' '.join(m['by'].replace('`', ' ').split()), ' '.join(p.text.replace('`', ' ').split())
    if re.match(r'#(?![0-9]+$)', by):
        return None, f'{by} is a comment, no command'

    def plain(x):      # CAT-05 is CAT-5
        return re.sub(r'((?:\b[a-z]{2,6}-|#|\bd))0+(?=[0-9]+\b)', r'\1', x.lower())
    is_web = re.match(r'https?://', by, re.I) and ' ' not in by
    one = web(by) if is_web else plain(by)
    if not one:
        return None, f'{by} is no web address the hive reads: give it plain, with nothing around it'
    if re.search(re.escape(f'{m["at"]} by {plain(by)}') + r'(?!\w)', plain(said)) or (is_web and one in map(web, re.findall(
            rf'{m["at"]} by [<(\["\']*(https?://\S+)', said, re.I))):
        return None, 'the promise cites that check itself, so it proves nothing of it'
    return f'checked {int(at)} by {one}', None


def web(address):
    """The one name of a web address, however it is spelled, or None when it is none. Coarse on purpose: http and https,
    capitals, a default port, an escaped letter, `/a/../5`, a last slash or a full stop after it make no other page, and two
    pages taken for one cost a line that says which check it was; one page taken for two would spend its proof twice."""
    m = WEB.fullmatch(html.unescape(address).rstrip('?!.,:;*_~\'")>]'))
    if not m or not 0 < int(m['port'] or 443) < 65536:
        return None
    path, mark, rest = re.fullmatch(r'([^?#]*)([?#]?)(.*)', re.sub(r'[?&]+(?=#|$)', '', m['rest'].rstrip('#'))).groups()
    path = os.path.normpath('/' + urllib.parse.unquote(path).strip('/')).rstrip('/')
    port = '' if (m['port'] or '').lstrip('0') in ('', '80', '443') else ':' + m['port'].lstrip('0')
    return 'https://' + urllib.parse.quote((m['host'] + port + path + (mark + urllib.parse.unquote(rest) if rest else '')).lower(), safe='/:?#=&')


def when(at):
    return time.strftime('%m-%d %H:%M', time.localtime(at))


def row(p):
    """A promise as a line: its id, where it comes from, its words."""
    return f'- {p.id} ({p.by}, {when(p.at)}): {p.text}'
