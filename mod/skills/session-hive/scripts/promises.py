"""What a chain of hand-offs still owes (e1213-41, e1213-43, e1213-72).

kit-lead-101 wrote down four jobs due when the runner resumes; seven later hand-offs said only that "the block stands",
and all four fell off. Reading promises out of what a session writes was tried first: six outside reads each found new
wordings that lost a job or took one off wrongly. So nothing is read out of prose. A session records each promise with
`hive.py promise "<one job>"`, which prints its id, and the ledger holds it until that id is closed:

  Done: p-3fa2c1 commit 1a2b3c4d5 [in ~/some/repo]
  Done: p-3fa2c1 file ~/notes/regrade.md
  Done: p-3fa2c1 checked [12-13 ]14:05 by CAT-5            (a ticket, #PR, D-record, web address or `command`)
  Dropped: p-3fa2c1 by e1213-34                            (a decision recorded as "drop: p-3fa2c1 …")

That is the whole grammar: one id to a line, one proof, no other word. A line in a hand-off that opens with Done or the
like, names an id and is in no such shape is a fault, and the hive refuses the hand-off rather than guess. So is one whose
proof does not hold: the commit or file must be there and newer than the promise, not one the promise cites itself, and
close no other promise. The hive can't tell whether a proof shows the job was done, only that it is real and its own.

The ledger is a file of records, only ever added to, and one lock covers reading it, checking against it and writing:
  promised, kept, dropped     a promise made and closed
  passed                      someone more holds a promise: a successor, a parent, whoever took it on. It takes it from
                              nobody, so only `kept` and `dropped` end one
  handed                      a session handed its work on to another: what it records from then on is passed there too
  same                        a session woken under a new id
So who answers for a promise stands in the ledger itself, and no other file has to be whole for it to be found. A line
that can't be read is counted and said.
"""
import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import subprocess
import time
from dataclasses import dataclass, field

TEXT_CAP = 600        # characters of a promise's words, refused past it and never cut (my default): one job is a line
ID = r'p-[0-9a-f]{6}'
ANY_ID = re.compile(rf'(?<![\w-]){ID}(?![\w-])')
WHOLE_PATH = r'(?:`(?P<{0}q>(?:~/|/)[^`]+)`|(?P<{0}p>(?:~/|/)[^\s`]+))'

SHAPE = re.compile(rf' {{0,3}}(?P<item>[-*+] +)?(?P<word>Done|Dropped): (?P<t>`?)(?P<id>{ID})(?P=t),? +(?P<proof>\S.*?)\.?[ \t]*')
COMMIT = re.compile(r'commit (?P<t>`?)(?P<hash>[0-9a-f]{7,40})(?P=t)(?: in ' + WHOLE_PATH.format('c') + ')?')
FILE = re.compile('file ' + WHOLE_PATH.format('f'))
CHECKED = re.compile(r'checked (?:(?P<day>[0-9]{2}-[0-9]{2}) )?(?P<at>[0-9]{2}:[0-9]{2}) by '
                     r'(?P<by>`[^`]*\w[^`]*`|[A-Z]{2,6}-[0-9]+|#[0-9]+|D[0-9]+|https?://[A-Za-z0-9][\w.-]*(?:[:/?#]\S*)?)')
BY_DECISION = re.compile(r'by (?P<decision>e[0-9]{4}-[0-9]+)')
DROPS = re.compile(rf'\s*drop: *(?P<ids>{ID}(?:, *{ID})*)(?![\w-])')       # how a decision says it drops a promise
IDISH = re.compile(r'\bp-[0-9a-f]{5,8}\b', re.I)
# a line meant as a done line, in the shape or not: it opens with the word, then a colon or the id itself
MEANT = re.compile(r'^[\W\d_]{0,40}(?:done|dropped|kept|landed|closed|answered|settled)\b(?:\s*\([^()]*\))?'
                   r'[\W_]{0,10}?(?::|(?=\bp-[0-9a-f]{5,8}\b))', re.I)
NEW_BLOCK = re.compile(r'\s*(?:[-*+>|#]|\d{1,3}[.)]\s|```|~~~|<!--|(?:Done|Dropped|[Mm]ap|[Ss]kills in use): )')
SHAPES = ('`Done: <id> commit <hash>` (with ` in <whole path>` for another repo than this session\'s), `Done: <id> file '
          '<whole path>`, `Done: <id> checked HH:MM by <a ticket, #PR, D-record, web address or command in backticks>`, or '
          '`Dropped: <id> by <decision id>`, with nothing else on the line')

FENCE = re.compile(r'^(?:[\s>]|[-*+]\s|\d{1,3}[.)]\s)*(```+|~~~+)([^`]*)$')      # in a quote or a list item too


# ---------- the ledger ----------

@dataclass
class Promise:
    id: str
    text: str
    at: float
    by: str              # the session that recorded it
    holders: list = field(default_factory=list)      # [{'name', 'id', 'roles': [role records]}]: each answers for it
    closed: dict = None      # the `kept` or `dropped` record that ended it


@dataclass
class Session:
    """Who asks: its name, its id, the roles it holds and the ids of the other live sessions."""
    name: str
    id: str
    roles: list = field(default_factory=list)
    others: set = field(default_factory=set)


def same_id(a, b):
    """Whether two session ids are one: the same, or a job's eight characters and the id that starts with them."""
    a, b = a or '', b or ''
    return bool(a and b) and (a == b or (min(len(a), len(b)) >= 8 and (a.startswith(b) or b.startswith(a))))


def role_tuple(r):
    return (os.path.realpath(os.path.expanduser(r.get('workspace') or '')), (r.get('area') or '').lower(), (r.get('role') or '').lower())


class Ledger:
    """The ledger as read, under its lock (`opened`). Raises OSError when it is there and can't be read."""

    def __init__(self, path):
        self.path = path
        self._read()

    def _read(self):
        self.found, self.damaged, self.used, self.handed, self.woken, self.raw = {}, [], set(), [], [], b''
        with contextlib.suppress(FileNotFoundError):
            with open(self.path, 'rb') as f:
                self.raw = f.read()
        later = []
        for n, raw in enumerate(self.raw.split(b'\n'), 1):
            if not raw.strip():
                continue
            try:
                r = json.loads(raw)
                _valid(r)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                self.damaged.append(n)
                continue
            kind = r['dir']
            if kind == 'handed':
                self.handed.append(r)
            elif kind == 'same':
                self.woken.append(r)
            elif kind != 'promised':
                later.append((n, r))
            elif r['id'] in self.found:
                self.damaged.append(n)
            else:
                self.found[r['id']] = Promise(r['id'], r['text'], r['at'], r.get('from') or '?', [_holder(r, 'from', 'fromId')])
        for n, r in later:
            p = self.found.get(r['id'])
            if not p:
                self.damaged.append(n)      # the line that recorded it is gone or damaged
            elif r['dir'] == 'passed':
                p.holders.append(_holder(r, 'to', 'toId'))
            else:
                p.closed = p.closed or r
                self.used.add(r['proof'])
        self.damaged.sort()

    def add(self, records):
        """Add records, on disk before it returns. A line cut short by a crash is ended first, so it takes no other with it."""
        if not records:
            return
        new = b''.join(json.dumps(r).encode() + b'\n' for r in records)
        with open(self.path, 'ab') as f:
            f.write(new if not self.raw or self.raw.endswith(b'\n') else b'\n' + new)
            f.flush()
            os.fsync(f.fileno())
        self._read()

    # who answers for what

    def names_and_ids(self, me):
        """A session's names, its own and the one it was started under, and every id it has had."""
        ids = [me.id] if me.id else []
        for i in ids:
            ids += [r['was'] for r in self.woken if same_id(r['now'], i) and r['was'] not in ids]
        names = {me.name} | {r['to'] for r in self.handed if any(same_id(r.get('toId'), i) for i in ids)}
        return names - {None, '', '?'}, ids

    def owed(self, me):
        """[Promise] still open that this session answers for: it, under an id or a name of its own, or a role it holds, was
        given it. A name counts unless the one it was given to is live as another session, so a doubt lists one too many."""
        names, ids = self.names_and_ids(me)
        roles = {role_tuple(r) for r in me.roles}

        def ours(h):
            return (any(same_id(h['id'], i) for i in ids) or roles & {role_tuple(r) for r in h['roles']}
                    or (h['name'] in names and not any(same_id(h['id'], o) for o in me.others)))
        return [p for p in self.found.values() if not p.closed and any(ours(h) for h in p.holders)]

    def after(self, me):
        """[(name, id)] of every session down the line from this one: whom it handed its work to, whom they did, and so on."""
        names, ids = self.names_and_ids(me)
        out, ids = [], set(ids)
        while True:
            new = [(r['to'], r.get('toId')) for r in self.handed if (r['to'], r.get('toId')) not in out and (
                any(same_id(r.get('fromId'), i) for i in ids)
                or (r.get('from') in names and not any(same_id(r.get('fromId'), o) for o in me.others)))]
            if not new:
                return list(dict.fromkeys(out))
            out += new
            names, ids = names | {n for n, _ in new}, ids | {i for _, i in new if i}
            while True:      # and under the ids they were woken with
                woken = {r['now'] for r in self.woken if any(same_id(r['was'], i) for i in ids)} - ids
                if not woken:
                    break
                ids |= woken

    def passing(self, promises, to, to_id, stamp, roles=()):
        """The records that make someone hold these promises too; none for one they hold already."""
        return [{'at': time.time(), 'dir': 'passed', 'id': p.id, **stamp, 'to': to, **({'toId': to_id} if to_id else {}),
                 **({'roles': list(roles)} if roles else {})} for p in promises
                if not any(h['name'] == to and (not to_id or same_id(h['id'], to_id)) for h in p.holders)]

    def pass_after(self, me, promises, stamp):
        """Pass promises to every session down the line; returns the names of those that hold one more for it."""
        new = [r for to, to_id in self.after(me) for r in self.passing(promises, to, to_id, stamp)]
        self.add(new)
        return list(dict.fromkeys(r['to'] for r in new))

    def record(self, text, stamp, roles):
        """Put a promise in the ledger; returns it. Its id is one no line has held, and a random one, so that a slip in
        copying it names no other promise."""
        pid = next(i for i in iter(lambda: 'p-' + secrets.token_hex(3), None) if i.encode() not in self.raw)
        self.add([{'at': time.time(), 'dir': 'promised', 'id': pid, **stamp, 'text': text, **({'roles': roles} if roles else {})}])
        return self.found[pid]

    def close(self, good, stamp, where):
        self.add([{'at': time.time(), 'dir': 'dropped' if word == 'Dropped' else 'kept', 'id': p.id, 'proof': what, **stamp, 'in': where}
                  for p, word, what in good])


def _valid(r):
    """Raises when a record lacks what its kind needs."""
    def words(*keys):
        return all(isinstance(r.get(k), str) and r[k].strip() for k in keys)

    def text_or_none(d, keys):
        return all(isinstance(d.get(k), (str, type(None))) for k in keys)
    kind, at, roles = r['dir'], r['at'], r.get('roles') or []
    needs = {'promised': lambda: words('id', 'text') and (words('from') or words('fromId')),
             'passed': lambda: words('id') and (words('to') or words('toId')),
             'kept': lambda: words('id', 'proof'), 'dropped': lambda: words('id', 'proof'),
             'handed': lambda: words('to') and (words('from') or words('fromId')), 'same': lambda: words('was', 'now')}
    if not (isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) and text_or_none(r, ('from', 'fromId', 'to', 'toId'))
            and isinstance(roles, list) and all(isinstance(x, dict) and text_or_none(x, ('workspace', 'area', 'role')) for x in roles)
            and needs[kind]() and ('id' not in r or re.fullmatch(ID, r['id']))):
        raise ValueError(kind)


def _holder(r, name, sid):
    return {'name': r.get(name), 'id': r.get(sid), 'roles': r.get('roles') or []}


@contextlib.contextmanager
def opened(path):
    """The ledger, for reading it and for adding to it what follows from what was read: nobody else adds meanwhile."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield Ledger(path)


# ---------- done lines ----------

def pasted(lines):
    """The line numbers of each paste between ``` or ~~~, its marks included; one never closed is no paste. As in
    Markdown, a paste ends at a mark as long as its first or longer, so one may hold another. (`places` is the strict
    reading, for done lines; this one is for a map and the user's rules.)"""
    out, first = set(), None
    for n, ln in lines:
        m = FENCE.match(ln)
        if m and first is None:
            first = (m.group(1), n)
        elif m and m.group(1).startswith(first[0]) and not m.group(2).strip():
            out |= set(range(first[1], n + 1))
            first = None
    return out


PASTE = re.compile(r'(?P<quotes>(?: {0,3}> ?)*) {0,3}(?:(?:[-*+]|\d{1,9}[.)]) {1,4})*(?P<mark>`{3,}|~{3,})(?P<info>.*)')
HIDES = re.compile(r'<!--|<\?|<!\[CDATA\[|<(pre|script|style|textarea|template)\b', re.I)
ENDS = {'<!--': '-->', '<?': '?>', '<![cdata[': ']]>'}
HEADING = re.compile(r' {0,3}(#{1,6})(?:[ \t]|$)')


def places(lines, how):
    """({line number: 'example', 'unclear' or 'how'}, the line where what is unclear starts) of a hand-off's lines; one in
    plain view is not in it. An example is in a paste, a comment or another block that shows or hides its text as it is.
    `how` is the heading of the block that quotes the user's rules, up to the next heading in plain view no deeper. Where
    Markdown leaves room for two readings (a paste never closed, or broken off by the end of the list or quote it is in, a
    comment with a paste's mark in it), every line from there on is unclear."""
    out, rules, kind, start, close, quotes, inset = {}, None, '', 0, '', 0, 0
    for n, ln in lines:
        ln = ln.expandtabs(4)
        if kind == 'paste':
            q = re.match(rf'(?: {{0,3}}> ?){{{quotes}}}', ln)
            rest = ln[q.end():] if q else ''
            if ln.strip() and (not q or (rest.strip() and _indent(rest) < inset)):
                kind = 'unclear'
            elif re.fullmatch(rf' {{0,3}}{re.escape(close[0])}{{{len(close)},}} *', rest[inset:]):
                out.update(dict.fromkeys(range(start, n + 1), 'example'))
                kind = ''
        elif kind == 'html' and re.search(r'`{3}|~{3}', ln):
            kind = 'unclear'
        elif not kind and (m := PASTE.match(ln)) and not (m['mark'][0] == '`' and '`' in m['info']):
            kind, start, close, quotes, inset = 'paste', n, m['mark'], m['quotes'].count('>'), m.start('mark') - m.end('quotes')
            continue
        elif kind != 'unclear':
            at, was = 0, kind
            while True:
                if kind:
                    end = ln.lower().find(close, at)
                    if end < 0:
                        break
                    at, kind = end + len(close), ''
                    if start != n:
                        out.update(dict.fromkeys(range(start, n + 1), 'example'))
                h = HIDES.search(ln, at)
                if not h:
                    break
                kind, start, at = 'html', n, h.end()
                close = f'</{h.group(1).lower()}>' if h.group(1) else ENDS[h.group(0).lower()]
            if was or kind:
                continue
            head = HEADING.match(ln)
            if how.match(ln.strip()):
                rules = len(re.match(r'#+', ln.strip()).group(0))
            elif head and rules is not None and len(head.group(1)) <= rules:
                rules = None
            if rules is not None:
                out[n] = 'how'
        if kind == 'unclear':
            break
    if kind:
        out.update({n: 'unclear' for n, _ in lines if n >= start})
    return out, start


def _indent(ln):
    ln = ln.expandtabs(4)
    return len(ln) - len(ln.lstrip())


def done_lines(lines, how=re.compile(r'(?!)')):
    """([(line number, id, word, proof)], [(line number, what it names, why)]) of a hand-off's [(number, line)]: its done
    lines, and the lines meant as one that the hive can't read for sure. An example is neither, nor what is in the
    block headed `how`."""
    out, faults, (place, start) = [], [], places(lines, how)
    for at, (n, ln) in enumerate(lines):
        ids = IDISH.findall(ln)
        if place.get(n) in ('example', 'how') or not ids or not MEANT.match(ln):
            continue
        m, after = SHAPE.fullmatch(ln), lines[at + 1][1] if at + 1 < len(lines) else ''
        before, over = lines[at - 1] if at else (0, '')
        under, why = next((x for _, x in lines[at + 1:] if x.strip()), ''), None
        if not m or len(ids) > 1:
            why = f'it is in none of the shapes the hive reads: {SHAPES}'
        elif place.get(n):
            why = (f'a paste or comment opens at line {start} and does not end for sure, so this may be part of it: close it, or put '
                   'the done lines above it')
        elif over.strip() and not m['item'] and place.get(before) != 'example' and not HEADING.match(over) and not SHAPE.fullmatch(over):
            why = 'it runs on from the line above: a done line stands alone, so leave a blank line before it'
        elif (after.strip() and not NEW_BLOCK.match(after)) or _indent(under) > _indent(ln):
            why = ('what is under it runs on from it or belongs to it: a done line stands alone, with a blank line after it and '
                   'nothing indented under it')
        if why:
            faults.append((n, ', '.join(ids), why))
        else:
            out.append((n, m['id'], m['word'], m['proof']))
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
            if not why and word == 'Done' and what in used:
                why = 'that proof closed another promise: each needs its own (`checked HH:MM by …` what shows this one)'
            if not why:
                used.add(what)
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


def _git(where, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        r = subprocess.run(['git', '--no-replace-objects', '-C', where, *args], capture_output=True, text=True, timeout=20, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    return r.stdout.strip() if r.returncode == 0 else ''


def _commit(m, p, cwd, never):
    where = os.path.expanduser(m['cq'] or m['cp'] or cwd)
    sha = _git(where, 'rev-parse', '--verify', '--quiet', m['hash'] + '^{commit}')
    if not sha or not sha.startswith(m['hash']):      # a branch or a tag may have a name that looks like a hash
        return None, f'there is no commit {m["hash"]} in {where} (one in another repo: `commit {m["hash"]} in <whole path>`)'
    made = _git(where, 'show', '-s', '--format=%ct', sha)
    if not made.isdigit() or int(made) < p.at:      # git keeps whole seconds: one of the same second may be older
        return None, f'commit {m["hash"]} is older than the promise ({when(p.at)}), so it can\'t have kept it'
    if any(sha.startswith(h.lower()) for h in re.findall(r'(?<![0-9A-Za-z])[0-9a-fA-F]{4,40}(?![0-9A-Za-z])', p.text)):
        return None, 'the promise cites that commit itself, so it proves nothing of it'
    return 'commit ' + sha, None


def _file(m, p, cwd, never):
    said = os.path.expanduser(m['fq'] or m['fp'])
    if said.endswith('/') or not os.path.isfile(said):
        return None, f'there is no file {said}'
    path = os.path.realpath(said)
    if any(path == x or path.startswith(x + os.sep) for x in map(os.path.realpath, never)):
        return None, 'a hand-off, or a file the hive keeps, proves nothing'
    st = os.stat(path)
    if st.st_mtime < p.at:
        return None, f'{said} was last changed before the promise ({when(p.at)}), so it can\'t show it was kept'
    if _cites(p.text, path) or _cites(p.text, said):
        return None, 'the promise cites that file itself, so it proves nothing of it'
    return f'file {st.st_dev}:{st.st_ino} {st.st_mtime_ns}', None      # whatever name it goes by


def _cites(text, path):
    """Whether a promise's words name this file: by its name, alone or with folders that fit, or by a whole path that leads
    to it (a link does). `old-notes.md` is not `notes.md`."""
    name = os.path.basename(path)
    for m in re.finditer(rf'(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)', text):
        said = re.search(r'[^\s`"\'“”‘’()\[\]<>*:,;]*$', text[:m.start()]).group(0) + name
        if os.path.normpath(os.path.expanduser(said)) == path or path.endswith(re.sub(r'^(?:\.{1,2}/)+', '', said)):
            return True
    pairs = ('``', '""', "''", '“”', '‘’', '()', '<>')
    said = [x for a, b in pairs for x in re.findall(f'{re.escape(a)}([^{re.escape(a + b)}]+){re.escape(b)}', text)]
    for x in said + [w.strip('`"\'“”‘’()[]<>*,;:!?') for w in text.split()]:
        for whole in (x, x.rstrip('.')):
            if whole.startswith(('/', '~')):
                with contextlib.suppress(OSError, ValueError):
                    if os.path.samefile(os.path.expanduser(whole), path):
                        return True
    return False


def _checked(m, p, cwd, never):
    now, year = time.time(), time.localtime().tm_year
    day = m['day'] or time.strftime('%m-%d')

    def stamp(y):
        return time.mktime(time.strptime(f'{y}-{day} {m["at"]}', '%Y-%m-%d %H:%M'))
    try:
        at = stamp(year)
        if at > now and m['day'] and p.at < stamp(year - 1):       # 12-31, written in January
            year, at = year - 1, stamp(year - 1)
    except (ValueError, OverflowError):
        return None, f'{day} {m["at"]} is no time'
    if at > now:
        return None, f'{day} {m["at"]} has not come yet (a check on another day: `checked 12-13 14:05 by …`)'
    if at < p.at:
        return None, f'{day} {m["at"]} is before the promise was made ({when(p.at)}), or in the same minute'
    by = ' '.join(m['by'].replace('`', ' ').split())
    if f'{m["at"]} by {by}' in ' '.join(p.text.replace('`', ' ').split()):
        return None, 'the promise cites that check itself, so it proves nothing of it'
    return f'checked {year}-{day} {m["at"]} by {by}', None


def when(at):
    return time.strftime('%m-%d %H:%M', time.localtime(at))


def row(p):
    """A promise as a line: its id, where it comes from, its words."""
    return f'- {p.id} ({p.by}, {when(p.at)}): {p.text}'
