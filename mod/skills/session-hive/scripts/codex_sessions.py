"""Codex sessions, in the shapes hive.py reads for Claude Code's.

  records(proc_start)     registry records (kind 'codex'), read fresh from the register codex/codex-shared keeps
  describe(path)          what a session is on: hive.describe's shape, from a Codex session file
  typed(path)             [(timestamp, text)] of what was typed in it: other sessions' messages left out
  open_tasks(id)         what it left running, in the shape of hive.open_tasks, from the Codex server
  send(id, text), start(cwd, name, prompt, …), archive(id)    through codex-shared; each returns why it failed

A Codex session has no process: the server loads it when someone writes in it. So it is never asleep or gone, only
idle, until it is archived. No register (codex-shared not set up) means no Codex sessions."""
import glob, json, os, subprocess

HOME = os.path.expanduser('~')
REGISTER = os.path.join(HOME, '.claude', 'codex-sessions')
TOOL = os.environ.get('HIVE_CODEX') or os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', '..', 'codex', 'codex-shared'))
LISTED_SECONDS = 24 * 3600   # a session quiet for longer still takes a message, but is left out of the peer list
PEER = '<cross-session-message'


def records(proc_start):
    out = []
    for f in glob.glob(os.path.join(REGISTER, '*.json')):
        try:
            with open(f) as fh:
                r = json.load(fh)
            sid, status = r['sessionId'], r['status']
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if status != 'idle' and proc_start(r.get('pid')) != str(r.get('procStart')):
            status = 'idle'   # the register's writer is gone, so nobody can say it still works
        out.append({'sessionId': sid, 'kind': 'codex', 'status': status, 'cwd': r.get('cwd') or '',
                    # an unnamed session's `name` is its first prompt: no address, so it goes by its id's end
                    'name': r['name'] if r.get('named') and r.get('name') else f'codex-{sid[-6:]}',
                    'title': '' if r.get('named') else r.get('name') or '',
                    'updatedAt': r.get('statusUpdatedAt') or 0, 'startedAt': r.get('startedAt'), 'path': r.get('path')})
    return out


def _events(path, *kinds):
    """(timestamp, payload) of the session file's events of these kinds; other lines are skipped unparsed."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                if not any(f'"{k}"' in line[:400] for k in kinds):
                    continue
                try:
                    r = json.loads(line)
                    yield r.get('timestamp') or '', r.get('payload') or {}
                except (ValueError, AttributeError):
                    continue
    except (OSError, TypeError):
        return


def typed(path):
    out = []
    for at, p in _events(path, 'UserMessage'):
        text = ' '.join(c.get('text') or '' for c in (p.get('item') or {}).get('content') or [] if isinstance(c, dict))
        if text.strip() and PEER not in text:
            out.append((at, text.strip()))
    return out


def describe(path, title=''):
    d = {'title': title, 'last': '', 'files': [], 'tokens': None}
    for _, text in typed(path):
        d['last'] = text
    for _, p in _events(path, 'token_count'):
        u = (p.get('info') or {}).get('last_token_usage') or {}
        d['tokens'] = u.get('total_tokens') or d['tokens']
    return d


def _run(args, timeout):
    """(what codex-shared printed, None) or (None, why it failed)."""
    try:
        p = subprocess.run([TOOL, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f'codex-shared did not answer: {e}'
    if p.returncode:
        return None, ((p.stderr or p.stdout).strip().splitlines() or ['codex-shared failed'])[-1]
    return p.stdout.strip(), None


def send(session_id, text, seconds=45):
    return _run(['--send', session_id, text], seconds)[1]


def start(cwd, name, prompt, model=None, effort=None):
    """(its id, None) or (None, why). It may write in its folder, under the user's guards: codex-shared refuses to
    start it on a server that doesn't have them."""
    flags = [x for k, v in (('--model', model), ('--effort', effort)) if v for x in (k, v)]
    said, why = _run(['--new', '--sandbox', 'workspace-write', '--cwd', cwd, '--name', name, *flags, '--', prompt], 120)
    return (said.splitlines()[-1], None) if said else (None, why or 'codex-shared gave no session id')


def open_tasks(session_id):
    said, why = _run(['--open', session_id], 60)
    try:
        return json.loads(said) if not why else [{'tool': 'unknown', 'what': f'Codex did not say what runs: {why}', 'id': '-'}]
    except ValueError:
        return [{'tool': 'unknown', 'what': f'Codex did not say what runs: {said[:80]}', 'id': '-'}]


def archive(session_id):
    return _run(['--archive', session_id], 60)[1]
