"""The map a goal-bound run's hand-offs point at (e1213-40, e1213-42, e1213-45): one file that says where everything
about the goal lives, so a hand-off need not. A hand-off names it on a line of its own, `map: <path>`.

A map can go stale quietly, so at each hand-off the hive refuses one that names a missing file, and fills the "What it
holds" column of its tables from each file's own description line (the line under its title); only "Open when" is typed:

  | File | What it holds | Open when |
  |---|---|---|
  | `notes/design.md` | filled by the hive | changing the layout |

The goal's final debrief writes a `> Closed: …` line into its header, and no hand-off may point at it after that.

What the hive fills in is the other file's words, not the map's: a path in it is not checked. In a column
headed File (or Path, Folder, Document) a name is checked with or without backticks.

A table's file resolves from the map's folder or its repo. Anywhere else in a map a short name often leans on a folder
named beside it ("`build/`: `notes.md`"), so it may sit in any folder the map names. A name with `<…>` in it is a
template, never checked, though the folder it is in counts as named. A relative name with neither a file's ending nor a
`/` at its end is a branch, a repo or a package, and is not checked either.
"""
import glob
import os
import re
import shutil
import tempfile

import promises

LINE = re.compile(r'^[ \t>*_-]*map[*_]*[ \t]*:(.*)$', re.I)
STARTS = re.compile(r'(?<![^\s`"\'“”(\[<*_:])(?:~|\.{1,2})?/(?!/)')       # a path that says where it starts
LINKED = re.compile(r'\[[^\[\]]*\]\((?:<([^<>]+)>|([^()\s<>]+))(?:\s+["\'][^()]*)?\)')       # [the plan](plan.md "a title")
MAP_END = re.compile(r'\.md(?![\w/-]|\.\w)')       # whatever marks, line numbers or words follow
FILES = re.compile(r'^[\s*_]*(?:files?|paths?|folders?|docs?|documents?)\b', re.I)
PART = re.compile(r'[,;]|\s(?:and|or|&|\+|/)\s')
CLOSED = re.compile(r'^>\s*closed: \d{4}-\d\d-\d\d\b', re.I)       # the line `close` writes; another "Closed: …" is the map's own text
TICKED = re.compile(r'`([^`\n]+)`')
ABSOLUTE = re.compile(r'(?<![\w.<>/:~-])(?:~|/(?:home|mnt|tmp|etc|usr|opt|srv|var|root|Users))/[^\s`"\'()\[\]{}|,;“”‘’]+')
ASIDE = re.compile(r'\([^()]*\)')
QUOTES = '`*()[]"\'“”‘’'
TRAILING = '.,:;!?…—–*_'
FILE_END = re.compile(r'\.(?:md|txt|jsonl?|ndjson|py|sh|[cm]?[jt]sx?|css|html?|ya?ml|toml|sql|csv|pdf|png|jpe?g|svg|log|tf|lock)$', re.I)
PRODUCT = re.compile(r'[A-Z]\w*\.js')        # Node.js, Next.js
LINES = re.compile(r':\d+(?:-\d+)?$|#.*$')
CELL = re.compile(r'(?<!\\)\|')
HOLDS = re.compile(r'^[\s*_]*what it holds[\s*_]*$', re.I)
HEADER_LINES = 12
HOLDS_CHARS = 240        # of a file's description line in the map's column (my default)


def named(lines):
    """The paths on a hand-off's `map:` lines, as written, from its [(line number, line)]; [] when it has none, or says
    there is none. More than one is for the writer to settle, never the hive's to pick: two maps, or an unquoted path with
    spaces that could end in two places. A line in a paste is an example."""
    out, pasted = [], promises.pasted(lines)
    for n, ln in lines:
        m = None if n in pasted else LINE.match(ln)
        if m:
            out += _on_map_line(m.group(1))
    return list(dict.fromkeys(out))


def _on_map_line(said):
    out = []
    ticked = [m.span() for m in TICKED.finditer(said)]
    for kind in (LINKED, TICKED):       # a link first: its label may stand between backticks
        for m in kind.finditer(said):
            if kind is LINKED and any(a < m.start() and m.end() < b for a, b in ticked):
                continue       # `~/goal/[archived](notes)/map.md` is one path, brackets and all
            p = next(g for g in m.groups() if g).strip()
            if STARTS.match(p) or p.endswith('.md'):
                out.append((m.start(), p))
            said = said[:m.start()] + '\n' * (m.end() - m.start()) + said[m.end():]
    for part in re.finditer(r'[^`\n]+', said):
        start = STARTS.search(part.group(0))
        if not start:
            out += [(part.start() + w.start(), p) for w in re.finditer(r'\S+', part.group(0))
                    for p in [w.group(0).strip(QUOTES).rstrip(TRAILING)] if p.endswith('.md')]
            continue
        # it runs to a word that ends in `.md`. With another one further on, the path may go on to that one ("my.md
        # map.md") or a second one start there: each reading is named, and the caller refuses more than one
        rest, at = part.group(0)[start.start():], part.start() + start.start()
        ends = list(MAP_END.finditer(rest))
        out += [(at, rest[:m.end()]) for m in ends] or [(at, rest.strip().strip(QUOTES).rstrip(TRAILING))]
    return [p for _, p in sorted(out)]


def names_map(text, path):
    """Whether a text names this map: by a path that leads to it, or by its file's name alone or with folders that fit."""
    real = os.path.realpath(os.path.expanduser(path))
    for ln in text.splitlines():
        for start in STARTS.finditer(ln):
            rest = ln[start.start():]
            if any(same(rest[:m.end()], path) for m in MAP_END.finditer(rest)):
                return True
        for p in (os.path.expanduser(path), real):
            for m in re.finditer(rf'(?<![\w.-]){re.escape(os.path.basename(p))}(?![\w-])', ln):
                said = re.search(r'[^\s`"\'“”‘’()\[\]<>*:,;]*$', ln[:m.end()]).group(0)
                if not said.startswith(('/', '~')) and p.endswith('/' + re.sub(r'^(?:\.{1,2}/)+', '', said)):
                    return True
    return False


def same(a, b):
    """Whether two paths name one file: a link and its target do."""
    a, b = os.path.expanduser(a), os.path.expanduser(b)
    return os.path.realpath(a) == os.path.realpath(b) or (os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b))


def not_markdown(path):
    """Why a file is no map, or None: the hive writes into a map, and a line of its own breaks a JSON file for every
    program that reads it. A link is what it leads to."""
    real = os.path.realpath(os.path.expanduser(path))
    return None if real.lower().endswith('.md') else f'{real} is not a Markdown file (.md)'


class NotMarkdown(ValueError):
    """A write refused: the file is no map, and is left as it was."""


def closed(text):
    return next((ln.strip() for ln in text.splitlines()[:HEADER_LINES] if CLOSED.match(ln)), None)


def _exists(path):
    path = re.sub(r'\{[^{}/]*,[^{}/]*\}', '*', path)
    return bool(glob.glob(path)) if '*' in path else os.path.exists(path)


def _roots(path):
    """The map's folder and, in a git repo, each folder above it up to the repo's top; for a link, its target's too."""
    out = []
    for at in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
        folder, above = os.path.dirname(at), []
        while folder != os.path.dirname(folder):
            above.append(folder)
            if os.path.exists(os.path.join(folder, '.git')):
                break
            folder = os.path.dirname(folder)
        else:
            above = above[:1]
        out += above
    return list(dict.fromkeys(out))


def _find(name, roots):
    """Where a path the map names is, or None."""
    full = os.path.expanduser(name)
    tries = [full] if os.path.isabs(full) else [os.path.join(r, full) for r in roots]
    return next((t for t in tries if _exists(t)), None)


def _is_file(said):
    return bool(re.search(r'\w', said) and '<' not in said and '://' not in said and not said.startswith(('-', '.md'))
                and (said.endswith('/') or FILE_END.search(said)) and not PRODUCT.fullmatch(said))


def _command(said):
    """Whether what stands between backticks runs something: `python3 run.py`, `~/bin/tool.py notes.md`."""
    first = os.path.expanduser(said.split(' ', 1)[0])
    return ' ' in said and bool(shutil.which(first) or re.search(r'\.(?:py|sh|[cm]?js)$', first))


def _paths(line):
    """The paths a line names, in its order: what stands between backticks when it is one path, each `~/…` or absolute
    one inside a command or in plain words."""
    out, rest = [], line
    for m in TICKED.finditer(line):
        said = LINES.sub('', m.group(1).strip())
        if '<' in said or '://' in said:
            whole = '<' in said and ' ' not in said
        elif said.startswith(('~/', '/')) and ' ' in said and _is_file(said) and not _command(said) and len(STARTS.findall(said)) == 1:
            whole = True        # `~/goal/work notes.md` is not the folder ~/goal/work
            out.append((m.start(), said))
        elif said.startswith(('~/', '/')):
            whole = _exists(os.path.expanduser(said)) or (' ' not in said and ABSOLUTE.match(said))
            if whole:
                out.append((m.start(), said))
        else:
            whole = ' ' not in said and not said.startswith(('-', '.md')) and (
                said.endswith('/') or (FILE_END.search(said) and not PRODUCT.fullmatch(said)))
            if whole:
                out.append((m.start(), said))
        if whole:       # read: what is left of the line is searched for plain paths
            rest = rest[:m.start()] + ' ' * (m.end() - m.start()) + rest[m.end():]
    for m in ABSOLUTE.finditer(rest):
        if '<' not in m.group(0):
            out.append((m.start(), LINES.sub('', m.group(0).rstrip(TRAILING))))
    return [p for _, p in sorted(out)]


def _rows(lines):
    """(line index, cells, which cell is "What it holds", which cells hold files) of each row of the map's tables that have that column. A table
    in a paste is an example, and a row with another number of cells (a code span with a `|` in it) can't be read."""
    col, width, files, pasted = None, 0, (), promises.pasted(list(enumerate(lines)))
    for n, ln in enumerate(lines):
        if n in pasted or not ln.lstrip().startswith('|'):
            col = None
            continue
        cells = CELL.split(ln.strip())
        if col is None:
            col, width = next((i for i, c in enumerate(cells) if HOLDS.match(c)), -1), len(cells)
            files = {i for i, c in enumerate(cells) if FILES.match(c)}
        elif 0 < col and len(cells) == width and not re.fullmatch(r'[\s|:-]+', ln):
            yield n, cells, col, files


def _file_cell(cell, roots):
    """The paths of a cell in a File column: one between backticks, a link's target, or plain, a list of them taken apart.
    A name with spaces is read whole ("old work.md" is not work.md), but for a command in backticks."""
    out = [p for m in LINKED.finditer(cell) for p in [LINES.sub('', m.group(1) or m.group(2))] if p and '://' not in p and '<' not in p]
    cell = rest = LINKED.sub(',', cell)
    for m in TICKED.finditer(cell):
        said, found = LINES.sub('', m.group(1).strip()), _paths(m.group(0))
        out += found or ([said] if _is_file(said) and (_find(said, roots) or not _command(said)) else [])
        rest = rest[:m.start()] + ',' * (m.end() - m.start()) + rest[m.end():]
    asides = [p.strip() for m in ASIDE.finditer(rest) for p in re.split(r'[\s,;]+', m.group(0)[1:-1])]
    out += [p for p in (LINES.sub('', a.strip(QUOTES).rstrip(TRAILING)) for a in asides) if _is_file(p)]      # "work.md (and gone.md)"
    for part in PART.split(ASIDE.sub(' ', rest)):
        said = LINES.sub('', part.strip().strip(QUOTES).rstrip(TRAILING))
        first = said.split(' ', 1)[0].rstrip(TRAILING)
        out += [said] if _is_file(said) else [first] if _is_file(first) else _paths(part)
    return out


def _holds(path, text):
    """(line index, cells, which cell is "What it holds", the paths its other cells say it is of, that file's own
    description or None, the file or None, the cells left for the map's own words) of each row of the map's tables. A row that names more than one file, or a pattern, has no one file."""
    roots = _roots(path)
    for n, cells, col, files in _rows(text.splitlines()):
        names = [p for i, c in enumerate(cells) if i in files or i < col for p in (_file_cell(c, roots) if i in files else _paths(c))]
        at = _find(names[0], roots) if len(names) == 1 and '*' not in names[0] else None
        said = description(at) if at else None
        typed = [c for i, c in enumerate(cells) if i >= col and i not in files and not (i == col and said is not None)]
        yield n, cells, col, names, said, at, typed


def missing(path, text):
    """[(line number, path)] of what the map names that is not there. What the hive fills in, or is about to, is the
    words of the file it describes, not the map's."""
    lines, own, roots, plain = text.splitlines(), text.splitlines(), _roots(path), {}
    for n, cells, col, names, said, _, typed in _holds(path, text):
        plain[n], lines[n] = names, '|'.join(typed)
        own[n] = '|'.join(c for i, c in enumerate(cells) if i != col or said is None)
    todo = [(n, p) for n, ln in enumerate(lines) for p in [*plain.get(n, ()), *_paths(ln)]]
    strict = [(n, p) for n, p in todo if n in plain or os.path.isabs(os.path.expanduser(p))]
    templates = [os.path.dirname(os.path.expanduser(m.group(0).split('<')[0])) for ln in own for m in ABSOLUTE.finditer(ln) if '<' in m.group(0)]
    out, loose, near = [], [x for x in todo if x not in strict], roots + [t for t in templates if os.path.isdir(t)]

    def found(at):
        for folder in (at.rstrip('/') if os.path.isdir(at) else None, os.path.dirname(at.rstrip('/'))):
            if folder and folder not in near:
                near.append(folder)
    for n, p in strict:
        at = _find(p, roots)
        if at:
            found(at)
        else:
            out.append((n + 1, p))
    while loose:
        left = []
        for n, p in loose:
            at = _find(p, near)
            if at:
                found(at)
            else:
                left.append((n, p))
        if len(left) == len(loose):
            break
        loose = left
    return sorted(out + [(n + 1, p) for n, p in loose])


def description(path):
    """A file's own description: the first `>` line under its title; a folder's is its `index.md`'s. None without one."""
    if os.path.isdir(path):
        path = os.path.join(path, 'index.md')
    if not path.endswith('.md'):
        return None
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            head = [f.readline().strip() for _ in range(HEADER_LINES)]
    except OSError:
        return None
    title = next((n for n, ln in enumerate(head) if ln.startswith('# ')), None)
    said = next((ln for ln in head[title + 1:] if ln), '') if title is not None else ''
    said = said.lstrip('> ').strip() if said.startswith('>') else ''
    return (said[:HOLDS_CHARS - 1].rstrip() + '…' if len(said) > HOLDS_CHARS else said) or None


def filled(path, text):
    """(the map's text with "What it holds" filled from each file, how many cells changed, the files in a table that
    have no description line: what was typed there stays, as it does in a row that names more than one file)."""
    lines, changed, bare = text.splitlines(keepends=True), 0, []
    for n, cells, col, names, said, at, _ in _holds(path, text):
        if said is None:
            bare += names if at else []
            continue
        cell = f" {re.sub(CELL, lambda m: chr(92) + '|', said)} "
        if cells[col].strip() != cell.strip():
            cells[col], changed = cell, changed + 1
            end = lines[n][len(lines[n].rstrip('\r\n')):]
            lines[n] = lines[n][:len(lines[n]) - len(lines[n].lstrip())] + '|'.join(cells) + end
    return ''.join(lines), changed, bare


def close(path, by, when):
    """Write the map's `> Closed:` line under its header; False when it has one. Raises NotMarkdown for any other file."""
    why = not_markdown(path)
    if why:
        raise NotMarkdown(why)
    with open(path, encoding='utf-8', newline='') as f:
        text = f.read()
    if closed(text):
        return False
    lines = text.splitlines(keepends=True)
    at = next((n + 1 for n, ln in enumerate(lines[:HEADER_LINES]) if ln.startswith('# ')), 0)
    while at < len(lines) and at < HEADER_LINES - 1 and lines[at].startswith('>'):
        at += 1
    if at and not lines[at - 1].endswith('\n'):
        lines[at - 1] += '\n'
    lines.insert(at, f'> Closed: {when} by {by}. The goal is done; no hand-off may point here.\n')
    write(path, ''.join(lines))
    return True


def write(path, text):
    """Replace the map whole or not at all, its mode kept. Raises NotMarkdown for any other file."""
    why = not_markdown(path)
    if why:
        raise NotMarkdown(why)
    path = os.path.realpath(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.map-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise
