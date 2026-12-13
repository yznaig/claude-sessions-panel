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

The ledger is a file of records, only ever added to: `promised`, `kept`, `dropped` and `passed`. Passing a promise on adds
someone who holds it and takes it from nobody, so only `kept` and `dropped` end one. A line of it that can't be read is
counted and said.
"""
import contextlib
import fcntl
import json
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

SHAPE = re.compile(rf' {{0,3}}(?:[-*+] +)?(?P<word>Done|Dropped): (?P<t>`?)(?P<id>{ID})(?P=t),? +(?P<proof>\S.*?)\.?\s*')
COMMIT = re.compile(r'commit (?P<t>`?)(?P<hash>[0-9a-f]{7,40})(?P=t)(?: in ' + WHOLE_PATH.format('c') + ')?')
FILE = re.compile('file ' + WHOLE_PATH.format('f'))
CHECKED = re.compile(r'checked (?:(?P<day>[0-9]{2}-[0-9]{2}) )?(?P<at>[0-9]{2}:[0-9]{2}) by '
                     r'(?P<by>`[^`]+`|[A-Z]{2,6}-[0-9]+|#[0-9]+|D[0-9]+|https?://\S+)')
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


@dataclass
class Promise:
    id: str
    text: str
    at: float
    by: str              # the session that recorded it
    holders: list = field(default_factory=list)      # [{'name', 'id', 'roles': [role records]}]: its chain answers for it
    closed: dict = None      # the `kept` or `dropped` record that ended it


# ---------- the ledger ----------

def load(path):
    """({id: Promise}, oldest first; the numbers of the lines that can't be read; the proofs already used). Raises OSError
    when the ledger is there and can't be read: the caller says so, since no list is not an empty one."""
    found, damaged, later, used = {}, [], [], set()
    try:
        with open(path, 'rb') as f:
            lines = f.read().split(b'\n')
    except FileNotFoundError:
        return {}, [], set()
    for n, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        try:
            r = json.loads(raw)
            kind, pid, at = r['dir'], r['id'], float(r['at'])
            if not re.fullmatch(ID, pid) or kind not in ('promised', 'passed', 'kept', 'dropped'):
                raise ValueError(kind)
            if kind == 'promised':
                if pid in found or not r['text'].strip():
                    raise ValueError(pid)
                found[pid] = Promise(pid, r['text'], at, r.get('from') or '?',
                                     [{'name': r.get('from'), 'id': r.get('fromId'), 'roles': r.get('roles') or []}])
            else:
                later.append((n, kind, pid, r))
        except (ValueError, KeyError, TypeError, AttributeError):
            damaged.append(n)
    for n, kind, pid, r in later:
        if pid not in found:
            damaged.append(n)      # the line that recorded it is gone or damaged
        elif kind == 'passed':
            found[pid].holders.append({'name': r.get('to'), 'id': r.get('toId'), 'roles': r.get('roles') or []})
        else:
            found[pid].closed = found[pid].closed or r
            used.add(r.get('proof'))
    return found, sorted(damaged), used - {None}


@contextlib.contextmanager
def _locked(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(path, records):
    """Add records, on disk before it returns. A line cut short by a crash is ended first, so it takes no other with it."""
    with open(path, 'ab+') as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b'\n':
                f.write(b'\n')
        f.write(b''.join(json.dumps(r).encode() + b'\n' for r in records))
        f.flush()
        os.fsync(f.fileno())


def add(path, records):
    if records:
        with _locked(path):
            _write(path, records)


def record(path, text, stamp, roles):
    """Put a promise in the ledger; returns its id, which no line of it has held. A random one, so that a slip in copying
    it names no other promise."""
    with _locked(path):
        held = b''
        if os.path.exists(path):
            with open(path, 'rb') as f:
                held = f.read()
        pid = next(i for i in iter(lambda: 'p-' + secrets.token_hex(3), None) if i.encode() not in held)
        _write(path, [{'at': time.time(), 'dir': 'promised', 'id': pid, **stamp, 'text': text,
                       **({'roles': roles} if roles else {})}])
    return pid


# ---------- done lines ----------

def pasted(lines):
    """The line numbers of each paste between ``` or ~~~, its marks included; one never closed is no paste. As in
    Markdown, a paste ends at a mark as long as its first or longer, so one may hold another."""
    out, opened = set(), None
    for n, ln in lines:
        m = FENCE.match(ln)
        if m and opened is None:
            opened = (m.group(1), n)
        elif m and m.group(1).startswith(opened[0]) and not m.group(2).strip():
            out |= set(range(opened[1], n + 1))
            opened = None
    return out


def _commented(lines):
    """The line numbers of each HTML comment of more than one line: nobody sees them rendered."""
    out, opened = set(), None
    for n, ln in lines:
        if opened is None and '<!--' in ln and '-->' not in ln.rsplit('<!--', 1)[1]:
            opened = n
        elif opened is not None and '-->' in ln:
            out |= set(range(opened, n + 1))
            opened = None
    return out


def _indent(ln):
    return len(ln.expandtabs(4)) - len(ln.expandtabs(4).lstrip())


def done_lines(lines):
    """([(line number, id, word, proof)], [(line number, what it names, why)]) of a hand-off's [(number, line)]: its done
    lines, and the lines meant as one that are in no shape the hive reads. What is in a paste or a comment is neither."""
    out, faults, skip = [], [], pasted(lines) | _commented(lines)
    for at, (n, ln) in enumerate(lines):
        ids = IDISH.findall(ln)
        if n in skip or not ids or not MEANT.match(ln):
            continue
        m, after = SHAPE.fullmatch(ln), next((x for k, x in lines[at + 1:at + 2] if k == n + 1), '')
        under = next((x for _, x in lines[at + 1:] if x.strip()), '')
        if not m or len(ids) > 1:
            faults.append((n, ', '.join(ids), f'it is in none of the shapes the hive reads: {SHAPES}'))
        elif (after.strip() and not NEW_BLOCK.match(after)) or _indent(under) > _indent(ln):
            faults.append((n, ids[0], 'what is under it runs on from it or belongs to it: a done line stands alone, with a blank '
                                      'line after it and nothing indented under it'))
        else:
            out.append((n, m['id'], m['word'], m['proof']))
    return out, faults


def check(done, ledger, mine, used, cwd, never, decisions):
    """([(Promise, word, what the proof is)], [(line number, id, why)]) of done_lines' first answer: those that close a
    promise and those that don't. `mine`: the ids this chain answers for; `used`: the proofs that closed others; `cwd`:
    where a bare commit is looked up; `never`: files and folders that prove nothing (the hand-off itself); `decisions`:
    [(decision id, its words)]. A line for a promise already closed says nothing new."""
    good, faults, used, seen = [], [], set(used), set()
    for n, pid, word, proof in done:
        p, why = ledger.get(pid), None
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
        r = subprocess.run(['git', '-C', where, *args], capture_output=True, text=True, timeout=20, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    return r.stdout.strip() if r.returncode == 0 else ''


def _commit(m, p, cwd, never):
    where = os.path.expanduser(m['cq'] or m['cp'] or cwd)
    sha = _git(where, 'rev-parse', '--verify', '--quiet', m['hash'] + '^{commit}')
    if not sha or not sha.startswith(m['hash']):      # a branch or a tag may have a name that looks like a hash
        return None, f'there is no commit {m["hash"]} in {where} (one in another repo: `commit {m["hash"]} in <whole path>`)'
    made = _git(where, 'show', '-s', '--format=%ct', sha)
    if not made.isdigit() or int(made) < int(p.at):
        return None, f'commit {m["hash"]} is older than the promise ({when(p.at)}), so it can\'t have kept it'
    if any(sha.startswith(h) for h in re.findall(r'\b[0-9a-f]{7,40}\b', p.text)):
        return None, 'the promise cites that commit itself, so it proves nothing of it'
    return 'commit ' + sha, None


def _file(m, p, cwd, never):
    said = os.path.expanduser(m['fq'] or m['fp'])
    path = os.path.realpath(said)
    if not os.path.isfile(path):
        return None, f'there is no file {said}'
    if any(path == x or path.startswith(x + os.sep) for x in map(os.path.realpath, never)):
        return None, 'a hand-off, or a file the hive keeps, proves nothing'
    changed = os.path.getmtime(path)
    if changed < int(p.at):
        return None, f'{said} was last changed before the promise ({when(p.at)}), so it can\'t show it was kept'
    if _cites(p.text, path) or _cites(p.text, said):
        return None, 'the promise cites that file itself, so it proves nothing of it'
    return f'file {path} {changed}', None


def _cites(text, path):
    """Whether a promise's words name this file: whole, or by its name alone or with folders that fit. `old-notes.md` is
    not `notes.md`."""
    for m in re.finditer(rf'(?<![\w.-]){re.escape(os.path.basename(path))}(?![\w-]|\.\w)', text):
        said = re.search(r'[^\s`"\'“”‘’()\[\]<>*:,;]*$', text[:m.end()]).group(0)
        if os.path.expanduser(said) == path or (
                not said.startswith(('/', '~')) and path.endswith('/' + re.sub(r'^(?:\.{1,2}/)+', '', said))):
            return True
    return False


def _checked(m, p, cwd, never):
    now, year = time.time(), time.localtime().tm_year
    day = m['day'] or time.strftime('%m-%d')

    def stamp(y):
        return time.mktime(time.strptime(f'{y}-{day} {m["at"]}', '%Y-%m-%d %H:%M'))
    try:
        at = stamp(year)
        if at > now + 60 and m['day'] and p.at < stamp(year - 1) + 60:       # 12-31, written in January
            at = stamp(year - 1)
    except (ValueError, OverflowError):
        return None, f'{day} {m["at"]} is no time'
    if at > now + 60:
        return None, f'{day} {m["at"]} has not come yet (a check on another day: `checked 12-13 14:05 by …`)'
    if at < int(p.at) // 60 * 60:
        return None, f'{day} {m["at"]} is before the promise was made ({when(p.at)})'
    return f'checked {day} {m["at"]} by {m["by"]}', None


def when(at):
    return time.strftime('%m-%d %H:%M', time.localtime(at))


def row(p):
    """A promise as a line: its id, where it comes from, its words."""
    return f'- {p.id} ({p.by}, {when(p.at)}): {p.text}'
